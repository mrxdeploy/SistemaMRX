from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required, get_jwt_identity
from app.models import db, Lote, BagProducao, MovimentacaoBag, ItemSeparadoProducao, ClassificacaoGrade, ItemSolicitacao, MaterialBase, Usuario, Fornecedor, Solicitacao, OrdemCompra, FornecedorTabelaPrecos, Configuracao
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy import func
from datetime import datetime, timedelta
from app.utils.datetime_br import now_brasilia
from app.services.estoque import calcular_resumo_estoque
import logging
import json

# Cache simples em memória para a flag de versão (evita query a cada sublote)
_versao_custo_medio_cache = {'valor': None}

def _get_versao_custo_medio() -> str:
    """Lê a versão do cálculo de custo médio do banco (com cache por requisição)."""
    if _versao_custo_medio_cache['valor'] is None:
        try:
            cfg = Configuracao.query.filter_by(chave='CUSTO_MEDIO_ESTOQUE_GERAL_VERSAO').first()
            _versao_custo_medio_cache['valor'] = cfg.valor if cfg else 'v2'
        except Exception:
            _versao_custo_medio_cache['valor'] = 'v2'
    return _versao_custo_medio_cache['valor']

def _invalidar_cache_versao():
    """Invalida o cache após alteração via endpoint."""
    _versao_custo_medio_cache['valor'] = None

logger = logging.getLogger(__name__)

bp = Blueprint('estoque_ativo', __name__, url_prefix='/api/estoque-ativo')

# Status de lotes ativos (incluindo sublotes criados na separação)
LOTES_ATIVOS_STATUS = ['em_estoque', 'disponivel', 'aprovado', 'em_producao', 'CRIADO_SEPARACAO', 'PROCESSADO', 'criado_separacao', 'processado', 'AGUARDANDO_SEPARACAO', 'EM_SEPARACAO']


_OC_STATUS_OK = [
    'aprovada', 'aprovada_adm', 'em_transporte', 'recebida',
    'conferida', 'conferido', 'em_conferencia', 'finalizada',
    'concluido', 'concluida'
]

def _get_preco_medio_oc(material_nome: str) -> float:
    """Preço médio ponderado do material a partir dos snapshots das OCs aprovadas.
    Mesmo critério usado na visão do Estoque Geral, garantindo consistência."""
    try:
        row = db.session.query(
            func.sum(ItemSolicitacao.preco_por_kg_snapshot * ItemSolicitacao.peso_kg).label('vpeso'),
            func.sum(ItemSolicitacao.peso_kg).label('peso')
        ).join(
            ItemSolicitacao.material
        ).join(
            ItemSolicitacao.solicitacao
        ).join(
            Solicitacao.ordem_compra
        ).filter(
            OrdemCompra.status.in_(_OC_STATUS_OK),
            ItemSolicitacao.preco_por_kg_snapshot > 0,
            ItemSolicitacao.peso_kg > 0,
            func.lower(MaterialBase.nome) == func.lower(material_nome)
        ).first()
        if row and row.peso and float(row.peso) > 0:
            return float(row.vpeso) / float(row.peso)
    except Exception:
        pass
    return 0.0


def _calcular_preco_kg_sublote(sublote):
    """Calcula o preço por kg de um sublote seguindo a cadeia de prioridades:
    1. PRECO_KG explícito nas observações
    2. Snapshot das OCs aprovadas (imutável — mesma fonte do Estoque Geral)
    3. valor_total / peso_atual do sublote (valor_total é mantido proporcional a peso_liquido)
    4. valor_total / peso_atual do lote pai
    5-7. OC lookup via solicitacao_id (tipo_lote, material_id, observações, fallback geral)
    """
    if not sublote:
        return 0

    peso_atual = float(sublote.peso_liquido or sublote.peso_total_kg or 0)

    # Prioridade 1: PRECO_KG explícito nas observações
    if sublote.observacoes:
        for parte in sublote.observacoes.split('|'):
            if parte.strip().startswith('PRECO_KG:'):
                try:
                    preco = float(parte.replace('PRECO_KG:', '').strip())
                    if preco > 0:
                        return preco
                except (ValueError, TypeError):
                    pass

    # Extrair nome do material (usado nas Prioridades 2 e 5+)
    nome_material = None
    if sublote.observacoes:
        for parte in sublote.observacoes.split('|'):
            p = parte.strip()
            if p.startswith('MATERIAL:') or p.startswith('MATERIAL_MANUAL:'):
                nome_material = p.replace('MATERIAL_MANUAL:', '').replace('MATERIAL:', '').strip()
                break
    if not nome_material and sublote.tipo_lote:
        nome_material = sublote.tipo_lote.nome

    # Prioridade 2: Snapshot das OCs aprovadas — fonte imutável, não é afetada por
    # consumos parciais do sublote. Mesma fonte usada pelo Estoque Geral na tela.
    if nome_material:
        pm_oc = _get_preco_medio_oc(nome_material)
        if pm_oc > 0:
            return pm_oc

    # Prioridade 3: valor_total / peso_atual do sublote.
    # valor_total é mantido proporcional a peso_liquido pela lógica de consumo FIFO,
    # portanto val/peso_atual é sempre o preço correto independente do consumo parcial.
    val_sublote = float(sublote.valor_total or 0)
    if val_sublote > 0 and peso_atual > 0:
        return val_sublote / peso_atual

    # Prioridade 4: valor_total / peso_atual do lote pai
    lote_pai = sublote.lote_pai if sublote.lote_pai_id else None
    if lote_pai:
        pai_val = float(lote_pai.valor_total or 0)
        pai_peso = float(lote_pai.peso_liquido or lote_pai.peso_total_kg or 0)
        if pai_val > 0 and pai_peso > 0:
            return pai_val / pai_peso
    
    # Prioridade 4: Buscar no Pedido de Compra Aprovado (OrdemCompra → ItemSolicitacao)
    # Encontrar a solicitação de origem (OC) do lote
    solicitacao_id = None
    if lote_pai and lote_pai.solicitacao_origem_id:
        solicitacao_id = lote_pai.solicitacao_origem_id
    elif sublote.solicitacao_origem_id:
        solicitacao_id = sublote.solicitacao_origem_id
    
    if solicitacao_id:
        # Verificar se existe um Pedido de Compra aprovado para esta Solicitação
        oc_aprovada = OrdemCompra.query.filter_by(
            solicitacao_id=solicitacao_id
        ).filter(
            OrdemCompra.status.in_(['aprovada', 'aprovada_adm', 'concluido', 'APROVADA', 'APROVADA_ADM', 'concluida', 'em_conferencia', 'conferida', 'conferido'])
        ).first()
        
        # Se não encontrou com status aprovado, pegar qualquer OC desta solicitação
        if not oc_aprovada:
            oc_aprovada = OrdemCompra.query.filter_by(
                solicitacao_id=solicitacao_id
            ).first()
        
        if oc_aprovada:
            # Buscar itens da solicitação vinculada ao pedido de compra aprovado
            tipo_lote_id = sublote.tipo_lote_id
            
            # Prioridade 4a: Buscar item específico por tipo_lote_id
            # Só é válido se o tipo_lote_id for exclusivo deste material na OC.
            # OCs criadas via compras.py usam tipo_lote_id_padrao igual para todos
            # os itens; nesses casos len(itens_especificos) == total da OC e não
            # podemos determinar qual item é o certo apenas pelo tipo_lote_id.
            if tipo_lote_id:
                itens_especificos = ItemSolicitacao.query.filter_by(
                    solicitacao_id=solicitacao_id,
                    tipo_lote_id=tipo_lote_id
                ).all()
                total_itens_oc = ItemSolicitacao.query.filter_by(
                    solicitacao_id=solicitacao_id
                ).count()
                # Só usar se corresponder a um subconjunto (não todos os itens da OC)
                if itens_especificos and len(itens_especificos) < total_itens_oc:
                    for item in itens_especificos:
                        preco_snap = float(item.preco_por_kg_snapshot or 0)
                        if preco_snap > 0:
                            return preco_snap
                    total_val = sum(float(i.valor_calculado or 0) for i in itens_especificos)
                    total_peso = sum(float(i.peso_kg or 0) for i in itens_especificos)
                    if total_peso > 0 and total_val > 0:
                        return total_val / total_peso
            
            # Prioridade 4b: Tentar buscar por material_id via nome do material
            nome_material = None
            if sublote.observacoes:
                for parte in sublote.observacoes.split('|'):
                    p = parte.strip()
                    if p.startswith('MATERIAL:') or p.startswith('MATERIAL_MANUAL:'):
                        nome_material = p.replace('MATERIAL_MANUAL:', '').replace('MATERIAL:', '').strip()
                        break
            # Usar tipo_lote.nome como fallback mesmo se observacoes existir sem MATERIAL:
            if not nome_material and sublote.tipo_lote:
                nome_material = sublote.tipo_lote.nome
            
            if nome_material:
                # Buscar material base pelo nome - primeiro match exato, depois parcial
                material_base = MaterialBase.query.filter(
                    func.lower(MaterialBase.nome) == func.lower(nome_material)
                ).first()
                if not material_base:
                    # Fallback: match parcial para nomes como "PLACA MARROM" vs "SUCATA PLACA MARROM"
                    material_base = MaterialBase.query.filter(
                        func.lower(MaterialBase.nome).like(f'%{nome_material.lower()}%')
                    ).first()
                if material_base:
                    item_especifico = ItemSolicitacao.query.filter_by(
                        solicitacao_id=solicitacao_id,
                        material_id=material_base.id
                    ).first()
                    if item_especifico:
                        preco_snap = float(item_especifico.preco_por_kg_snapshot or 0)
                        if preco_snap > 0:
                            return preco_snap
                        val_calc = float(item_especifico.valor_calculado or 0)
                        peso_item = float(item_especifico.peso_kg or 0)
                        if val_calc > 0 and peso_item > 0:
                            return val_calc / peso_item

            # Prioridade 4c: buscar por texto nas observações do item da OC.
            # OCs criadas via compras.py não preenchem material_id mas gravam
            # observacoes="Material: {codigo} - {nome}". Essa busca resolve o caso.
            if nome_material:
                nome_lower_4c = nome_material.lower()
                todos_itens_4c = ItemSolicitacao.query.filter_by(
                    solicitacao_id=solicitacao_id
                ).all()
                for item_oc in todos_itens_4c:
                    if item_oc.observacoes and nome_lower_4c in item_oc.observacoes.lower():
                        preco_snap = float(item_oc.preco_por_kg_snapshot or 0)
                        if preco_snap > 0:
                            return preco_snap
                        val_calc = float(item_oc.valor_calculado or 0)
                        peso_item = float(item_oc.peso_kg or 0)
                        if val_calc > 0 and peso_item > 0:
                            return val_calc / peso_item

            # Prioridade 5: Fallback com suporte a rollback via flag de versão
            itens_todos = ItemSolicitacao.query.filter_by(
                solicitacao_id=solicitacao_id
            ).all()
            if itens_todos:
                # v1 (legado): média de TODOS os itens da OC (comportamento anterior à correção)
                # v2 (padrão): filtra pelo material específico antes de usar média geral
                usar_v2 = _get_versao_custo_medio() != 'v1'

                itens_a_usar = itens_todos
                if usar_v2:
                    itens_filtrados = []
                    # 5a: filtrar por tipo_lote_id — só válido se reduzir a lista
                    # (evita o caso padrao onde todos os itens da OC têm o mesmo tipo_lote_id)
                    if tipo_lote_id:
                        temp = [i for i in itens_todos if i.tipo_lote_id == tipo_lote_id]
                        if 0 < len(temp) < len(itens_todos):
                            itens_filtrados = temp
                    # 5b: filtrar por material_id via nome parcial
                    if not itens_filtrados and nome_material:
                        mat_b = MaterialBase.query.filter(
                            func.lower(MaterialBase.nome).like(f'%{nome_material.lower()}%')
                        ).first()
                        if mat_b:
                            itens_filtrados = [i for i in itens_todos if i.material_id == mat_b.id]
                    # 5c: filtrar por observações do item (OCs do compras.py)
                    if not itens_filtrados and nome_material:
                        nome_lower_5c = nome_material.lower()
                        itens_filtrados = [
                            i for i in itens_todos
                            if i.observacoes and nome_lower_5c in i.observacoes.lower()
                        ]
                    if itens_filtrados:
                        itens_a_usar = itens_filtrados

                precos_snap = [float(i.preco_por_kg_snapshot or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0]
                if precos_snap:
                    total_val = sum(float(i.preco_por_kg_snapshot or 0) * float(i.peso_kg or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0)
                    total_peso = sum(float(i.peso_kg or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0)
                    if total_peso > 0:
                        return total_val / total_peso

                total_val = sum(float(i.valor_calculado or 0) for i in itens_a_usar)
                total_peso = sum(float(i.peso_kg or 0) for i in itens_a_usar)
                if total_peso > 0 and total_val > 0:
                    return total_val / total_peso
    
    return 0


def _calcular_preco_kg_sublote_debug(sublote):
    """Versão debug de _calcular_preco_kg_sublote — retorna (preco, caminho) em vez de só preco."""
    if not sublote:
        return 0, 'sublote_nulo'

    peso_atual = float(sublote.peso_liquido or sublote.peso_total_kg or 0)

    if sublote.observacoes:
        for parte in sublote.observacoes.split('|'):
            if parte.strip().startswith('PRECO_KG:'):
                try:
                    preco = float(parte.replace('PRECO_KG:', '').strip())
                    if preco > 0:
                        return preco, 'P1_observacoes_PRECO_KG'
                except:
                    pass

    val_sublote = float(sublote.valor_total or 0)
    if val_sublote > 0 and peso_atual > 0:
        return val_sublote / peso_atual, 'P2_valor_total_sublote'

    lote_pai = sublote.lote_pai if sublote.lote_pai_id else None
    if lote_pai:
        pai_val = float(lote_pai.valor_total or 0)
        pai_peso = float(lote_pai.peso_liquido or lote_pai.peso_total_kg or 0)
        if pai_val > 0 and pai_peso > 0:
            return pai_val / pai_peso, 'P3_valor_total_lote_pai'

    solicitacao_id = None
    if lote_pai and lote_pai.solicitacao_origem_id:
        solicitacao_id = lote_pai.solicitacao_origem_id
    elif sublote.solicitacao_origem_id:
        solicitacao_id = sublote.solicitacao_origem_id

    if not solicitacao_id:
        return 0, 'P_sem_solicitacao_id'

    oc_aprovada = OrdemCompra.query.filter_by(solicitacao_id=solicitacao_id).filter(
        OrdemCompra.status.in_(['aprovada', 'aprovada_adm', 'concluido', 'APROVADA', 'APROVADA_ADM',
                                 'concluida', 'em_conferencia', 'conferida', 'conferido'])
    ).first() or OrdemCompra.query.filter_by(solicitacao_id=solicitacao_id).first()

    if not oc_aprovada:
        return 0, 'P_sem_oc'

    tipo_lote_id = sublote.tipo_lote_id
    total_itens_oc = ItemSolicitacao.query.filter_by(solicitacao_id=solicitacao_id).count()

    if tipo_lote_id:
        itens_esp = ItemSolicitacao.query.filter_by(solicitacao_id=solicitacao_id, tipo_lote_id=tipo_lote_id).all()
        if itens_esp and len(itens_esp) < total_itens_oc:
            for i in itens_esp:
                if float(i.preco_por_kg_snapshot or 0) > 0:
                    return float(i.preco_por_kg_snapshot), 'P4a_tipo_lote_id_unico_snapshot'
            tv = sum(float(i.valor_calculado or 0) for i in itens_esp)
            tp = sum(float(i.peso_kg or 0) for i in itens_esp)
            if tp > 0 and tv > 0:
                return tv / tp, 'P4a_tipo_lote_id_unico_calculado'

    nome_material = None
    if sublote.observacoes:
        for parte in sublote.observacoes.split('|'):
            p = parte.strip()
            if p.startswith('MATERIAL:') or p.startswith('MATERIAL_MANUAL:'):
                nome_material = p.replace('MATERIAL_MANUAL:', '').replace('MATERIAL:', '').strip()
                break
    if not nome_material and sublote.tipo_lote:
        nome_material = sublote.tipo_lote.nome

    if nome_material:
        mat_b = MaterialBase.query.filter(func.lower(MaterialBase.nome) == func.lower(nome_material)).first()
        if not mat_b:
            mat_b = MaterialBase.query.filter(func.lower(MaterialBase.nome).like(f'%{nome_material.lower()}%')).first()
        if mat_b:
            item_esp = ItemSolicitacao.query.filter_by(solicitacao_id=solicitacao_id, material_id=mat_b.id).first()
            if item_esp:
                if float(item_esp.preco_por_kg_snapshot or 0) > 0:
                    return float(item_esp.preco_por_kg_snapshot), 'P4b_material_id_snapshot'
                vc = float(item_esp.valor_calculado or 0)
                pk = float(item_esp.peso_kg or 0)
                if vc > 0 and pk > 0:
                    return vc / pk, 'P4b_material_id_calculado'

        nome_lower = nome_material.lower()
        todos = ItemSolicitacao.query.filter_by(solicitacao_id=solicitacao_id).all()
        for item_oc in todos:
            if item_oc.observacoes and nome_lower in item_oc.observacoes.lower():
                if float(item_oc.preco_por_kg_snapshot or 0) > 0:
                    return float(item_oc.preco_por_kg_snapshot), 'P4c_observacoes_snapshot'
                vc = float(item_oc.valor_calculado or 0)
                pk = float(item_oc.peso_kg or 0)
                if vc > 0 and pk > 0:
                    return vc / pk, 'P4c_observacoes_calculado'

    itens_todos = ItemSolicitacao.query.filter_by(solicitacao_id=solicitacao_id).all()
    if not itens_todos:
        return 0, 'P5_sem_itens'

    itens_a_usar = itens_todos
    caminho_p5 = 'P5_todos_itens'

    if _get_versao_custo_medio() != 'v1':
        itens_f = []
        if tipo_lote_id:
            temp = [i for i in itens_todos if i.tipo_lote_id == tipo_lote_id]
            if 0 < len(temp) < len(itens_todos):
                itens_f = temp
                caminho_p5 = 'P5a_tipo_lote_filtrado'
        if not itens_f and nome_material:
            mat_b2 = MaterialBase.query.filter(func.lower(MaterialBase.nome).like(f'%{nome_material.lower()}%')).first()
            if mat_b2:
                itens_f = [i for i in itens_todos if i.material_id == mat_b2.id]
                if itens_f:
                    caminho_p5 = 'P5b_material_id_filtrado'
        if not itens_f and nome_material:
            nl = nome_material.lower()
            itens_f = [i for i in itens_todos if i.observacoes and nl in i.observacoes.lower()]
            if itens_f:
                caminho_p5 = 'P5c_observacoes_filtrado'
        if itens_f:
            itens_a_usar = itens_f

    ps = [float(i.preco_por_kg_snapshot or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0]
    if ps:
        tv = sum(float(i.preco_por_kg_snapshot or 0) * float(i.peso_kg or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0)
        tp = sum(float(i.peso_kg or 0) for i in itens_a_usar if float(i.preco_por_kg_snapshot or 0) > 0)
        if tp > 0:
            return tv / tp, caminho_p5 + '_snapshot'

    tv = sum(float(i.valor_calculado or 0) for i in itens_a_usar)
    tp = sum(float(i.peso_kg or 0) for i in itens_a_usar)
    if tp > 0 and tv > 0:
        return tv / tp, caminho_p5 + '_calculado'

    return 0, 'P5_sem_preco'


@bp.route('/debug-custo-medio', methods=['GET'])
@jwt_required()
def debug_custo_medio():
    """
    GET /api/estoque-ativo/debug-custo-medio?material=SUCATA PLACA MARROM&limite=10
    Retorna o caminho de cálculo para sublotes do material informado (apenas admin/gestor).
    """
    usuario_id = get_jwt_identity()
    usuario = Usuario.query.get(usuario_id)
    if not usuario or usuario.tipo not in ('admin', 'gestor'):
        return jsonify({'erro': 'Acesso negado'}), 403

    nome = request.args.get('material', '').strip()
    limite = min(max(int(request.args.get('limite', 20)), 1), 200)

    if not nome:
        return jsonify({'erro': 'Informe ?material=NOME DO MATERIAL'}), 400

    sublotes = Lote.query.filter(
        Lote.status.in_(LOTES_ATIVOS_STATUS),
        Lote.lote_pai_id.isnot(None),
        Lote.bloqueado == False
    ).join(Lote.tipo_lote).filter(
        func.lower(Lote.tipo_lote.property.mapper.class_.nome).like(f'%{nome.lower()}%')
    ).limit(limite).all()

    if not sublotes:
        # fallback: buscar sem join por tipo_lote
        sublotes = Lote.query.filter(
            Lote.status.in_(LOTES_ATIVOS_STATUS),
            Lote.lote_pai_id.isnot(None),
            Lote.bloqueado == False
        ).limit(limite).all()

    resultado = []
    caminhos = {}
    for s in sublotes:
        preco, caminho = _calcular_preco_kg_sublote_debug(s)
        caminhos[caminho] = caminhos.get(caminho, 0) + 1
        sol_id = None
        lp = s.lote_pai if s.lote_pai_id else None
        if lp and lp.solicitacao_origem_id:
            sol_id = lp.solicitacao_origem_id
        elif s.solicitacao_origem_id:
            sol_id = s.solicitacao_origem_id
        resultado.append({
            'sublote_id': s.id,
            'tipo_lote': s.tipo_lote.nome if s.tipo_lote else None,
            'peso_kg': float(s.peso_liquido or s.peso_total_kg or 0),
            'preco_calculado': round(preco, 4),
            'caminho': caminho,
            'solicitacao_id': sol_id,
            'tem_observacoes': bool(s.observacoes),
            'obs_preview': (s.observacoes or '')[:80],
        })

    return jsonify({
        'material_buscado': nome,
        'total_sublotes_analisados': len(resultado),
        'resumo_caminhos': caminhos,
        'detalhes': resultado
    })


@bp.route('/dashboard', methods=['GET'])
@jwt_required()
def dashboard_estoque_ativo():
    try:
        return jsonify(calcular_resumo_estoque())
    except Exception as e:
        logger.error(f'Erro ao carregar dashboard estoque ativo: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/lotes', methods=['GET'])
@jwt_required()
def listar_lotes_ativos():
    try:
        status = request.args.get('status')
        
        # Carregar apenas LOTES PRINCIPAIS (sem lote_pai_id)
        # Os sublotes serão carregados através do relacionamento
        query = Lote.query.options(
            joinedload(Lote.tipo_lote),
            joinedload(Lote.fornecedor),
            selectinload(Lote.sublotes).options(
                joinedload(Lote.tipo_lote),
                joinedload(Lote.fornecedor)
            )
        ).filter(
            Lote.bloqueado == False,
            Lote.lote_pai_id.is_(None)  # Apenas lotes principais
        )

        if status:
            query = query.filter(Lote.status == status)
        else:
            query = query.filter(Lote.status.in_(LOTES_ATIVOS_STATUS))

        lotes = query.order_by(Lote.data_criacao.desc()).limit(200).all()

        logger.info(f'📦 Encontrados {len(lotes)} lotes principais ativos')

        resultado = []
        for lote in lotes:
            lote_dict = lote.to_dict()
            
            # Carregar sublotes com informações completas
            sublotes_data = []
            peso_total_sublotes = 0
            
            if lote.sublotes:
                logger.info(f'   Lote {lote.numero_lote} tem {len(lote.sublotes)} sublotes')
                for sublote in lote.sublotes:
                    # Usar peso_liquido se disponível, senão peso_total_kg
                    peso_sublote = float(sublote.peso_liquido) if sublote.peso_liquido else float(sublote.peso_total_kg) if sublote.peso_total_kg else 0
                    
                    sublote_dict = {
                        'id': sublote.id,
                        'numero_lote': sublote.numero_lote,
                        'tipo_lote_id': sublote.tipo_lote_id,
                        'tipo_lote_nome': sublote.tipo_lote.nome if sublote.tipo_lote else 'N/A',
                        'peso_total_kg': float(sublote.peso_total_kg) if sublote.peso_total_kg else 0,
                        'peso_liquido': float(sublote.peso_liquido) if sublote.peso_liquido else 0,
                        'status': sublote.status,
                        'qualidade_recebida': sublote.qualidade_recebida,
                        'localizacao_atual': sublote.localizacao_atual,
                        'observacoes': sublote.observacoes,
                        'data_criacao': sublote.data_criacao.isoformat() if sublote.data_criacao else None
                    }
                    sublotes_data.append(sublote_dict)
                    peso_total_sublotes += peso_sublote
            
            lote_dict['sublotes'] = sublotes_data
            lote_dict['total_sublotes'] = len(sublotes_data)
            lote_dict['peso_total_sublotes'] = round(peso_total_sublotes, 2)
            
            logger.info(f'   → {lote.numero_lote}: {len(sublotes_data)} sublotes, {peso_total_sublotes:.2f} kg separados')
            
            resultado.append(lote_dict)

        logger.info(f'✅ Retornando {len(resultado)} lotes com sublotes')
        return jsonify(resultado)
        
    except Exception as e:
        logger.error(f'❌ Erro ao listar lotes ativos: {str(e)}')
        import traceback
        traceback.print_exc()
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags', methods=['GET'])
@jwt_required()
def listar_bags_estoque():
    try:
        status = request.args.get('status')
        categoria = request.args.get('categoria')
        
        query = BagProducao.query.options(
            joinedload(BagProducao.classificacao_grade),
            joinedload(BagProducao.criado_por)
        )

        if status:
            query = query.filter(BagProducao.status == status)
        else:
            # 'expedido' excluído por padrão — saíram fisicamente do estoque
            query = query.filter(BagProducao.status.in_(['devolvido_estoque', 'cheio', 'aberto', 'enviado_refinaria']))

        if categoria:
            # O frontend pode enviar 'HIGH_GRADE', 'MG1', etc. e o banco pode ter 'high', 'mid_grade_1', etc.
            cat_lower = categoria.lower()
            if cat_lower in ['high_grade', 'high']:
                query = query.join(ClassificacaoGrade).filter(func.lower(ClassificacaoGrade.categoria).like('%high%'))
            elif cat_lower in ['mg1', 'mid_grade', 'mid_grade_1']:
                query = query.join(ClassificacaoGrade).filter(
                    (func.lower(ClassificacaoGrade.categoria) == 'mg1') | 
                    (func.lower(ClassificacaoGrade.categoria).like('%mid_grade_1%')) |
                    (func.lower(ClassificacaoGrade.categoria).like('%mid_grade%'))
                )
            elif cat_lower in ['mg2', 'mid_grade_2']:
                query = query.join(ClassificacaoGrade).filter(
                    (func.lower(ClassificacaoGrade.categoria) == 'mg2') | 
                    (func.lower(ClassificacaoGrade.categoria).like('%mid_grade_2%'))
                )
            elif cat_lower in ['low_grade', 'low']:
                query = query.join(ClassificacaoGrade).filter(func.lower(ClassificacaoGrade.categoria).like('%low%'))
            else:
                query = query.join(ClassificacaoGrade).filter(func.lower(ClassificacaoGrade.categoria) == cat_lower)

        bags = query.order_by(BagProducao.data_criacao.desc()).limit(200).all()

        resultado = []
        for bag in bags:
            bag_dict = bag.to_dict()
            
            itens = ItemSeparadoProducao.query.options(
                joinedload(ItemSeparadoProducao.classificacao_grade)
            ).filter_by(bag_id=bag.id).all()
            itens_data = []
            tem_lotes_origem = False
            
            # Agregar itens por classificação
            itens_por_classificacao = {}
            for item in itens:
                item_dict = item.to_dict()
                is_eg = bool(item.observacoes and item.observacoes.startswith('ESTOQUE_GERAL:'))
                item_dict['is_estoque_geral'] = is_eg
                if is_eg:
                    item_dict['fornecedor'] = 'Montante dos Fornecedores'
                    item_dict['origem_label'] = 'Estoque Geral (Montante dos Fornecedores)'
                    try:
                        meta_eg = json.loads(item.observacoes.replace('ESTOQUE_GERAL:', '', 1))
                        item_dict['pm_kg'] = float(meta_eg.get('pm_kg', 0))
                        item_dict['fornecedores_consumidos'] = meta_eg.get('fornecedores_consumidos', [])
                    except:
                        pass
                else:
                    item_dict['origem_label'] = 'Lote individual'
                    if item.entrada_estoque_id:
                        sub = Lote.query.options(joinedload(Lote.fornecedor), joinedload(Lote.lote_pai)).get(item.entrada_estoque_id)
                        if sub:
                            item_dict['lote_origem_numero'] = sub.numero_lote
                            if sub.fornecedor:
                                item_dict['fornecedor'] = sub.fornecedor.nome
                            elif sub.lote_pai and sub.lote_pai.fornecedor:
                                item_dict['fornecedor'] = sub.lote_pai.fornecedor.nome
                            item_dict['origem_label'] = f"Lote {sub.numero_lote} ({item_dict.get('fornecedor', 'N/A')})"

                itens_data.append(item_dict)
                if item.ordem_producao_id or item.entrada_estoque_id:
                    tem_lotes_origem = True
                
                # Agregar por classificação
                classif_nome = item.classificacao_grade.nome if item.classificacao_grade else 'Sem classificação'
                if classif_nome not in itens_por_classificacao:
                    itens_por_classificacao[classif_nome] = {
                        'nome': classif_nome,
                        'peso_total_kg': 0,
                        'quantidade_itens': 0
                    }
                itens_por_classificacao[classif_nome]['peso_total_kg'] += float(item.peso_kg or 0)
                itens_por_classificacao[classif_nome]['quantidade_itens'] += 1
            
            bag_dict['itens'] = itens_data
            bag_dict['origem_lotes'] = tem_lotes_origem

            # Calcular valor total e preço médio do bag a partir dos itens
            total_valor_bag = 0.0
            for it in itens:
                v = float(it.valor_estimado or it.custo_proporcional or 0)
                if v <= 0 and it.observacoes and it.observacoes.startswith('ESTOQUE_GERAL:'):
                    try:
                        meta = json.loads(it.observacoes.replace('ESTOQUE_GERAL:', '', 1))
                        pm = float(meta.get('pm_kg', 0))
                        if pm > 0:
                            v = round(pm * float(it.peso_kg or 0), 2)
                    except Exception:
                        pass
                total_valor_bag += v
            peso_bag = float(bag.peso_acumulado or 0)
            bag_dict['valor_total_bag'] = round(total_valor_bag, 2)
            bag_dict['preco_medio_bag'] = round(total_valor_bag / peso_bag, 2) if peso_bag > 0 else 0.0

            bag_dict['itens_por_classificacao'] = sorted(
                itens_por_classificacao.values(),
                key=lambda x: x['peso_total_kg'],
                reverse=True
            )
            
            # Determinar categoria exibição baseada nos itens
            categorias_presentes = set()
            for item in itens:
                if item.classificacao_grade and item.classificacao_grade.categoria:
                    categorias_presentes.add(item.classificacao_grade.categoria)
                else:
                    categorias_presentes.add('OUTROS')

            categoria_nomes_map = {
                'high_grade': 'High',
                'high': 'High',
                'mid_grade': 'MG1',
                'mid_grade_1': 'MG1',
                'mg1': 'MG1',
                'mid_grade_2': 'MG2',
                'mg2': 'MG2',
                'low_grade': 'Low',
                'low': 'Low',
                'residuo': 'Residuo',
                'diversos': 'Diversos'
            }

            if len(categorias_presentes) == 1:
                cat = list(categorias_presentes)[0]
                bag_dict['categoria_exibicao'] = cat
                bag_dict['categoria_nome'] = categoria_nomes_map.get(cat.lower(), cat.replace('_', ' ').title())
            elif len(categorias_presentes) > 1:
                bag_dict['categoria_exibicao'] = 'DIVERSOS'
                bag_dict['categoria_nome'] = 'Diversos'
            else:
                # Se não houver itens, mantém a lógica original do bag
                if bag.classificacao_grade:
                    cat = bag.classificacao_grade.categoria
                    cat_lower = cat.lower() if cat else ''
                    bag_dict['categoria_exibicao'] = cat
                    bag_dict['categoria_nome'] = categoria_nomes_map.get(cat_lower, cat.replace('_', ' ').title())
            
            resultado.append(bag_dict)

        return jsonify(resultado)
    except Exception as e:
        logger.error(f'Erro ao listar bags do estoque: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/lotes/<int:lote_id>/sublotes', methods=['GET'])
@jwt_required()
def obter_sublotes(lote_id):
    try:
        lote = Lote.query.get_or_404(lote_id)
        
        sublotes = Lote.query.options(
            joinedload(Lote.tipo_lote),
            joinedload(Lote.fornecedor)
        ).filter_by(lote_pai_id=lote_id).all()
        
        resultado = [sublote.to_dict() for sublote in sublotes]
        return jsonify(resultado)
    except Exception as e:
        logger.error(f'Erro ao obter sublotes do lote {lote_id}: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/<int:bag_id>/itens', methods=['GET'])
@jwt_required()
def obter_itens_bag(bag_id):
    try:
        bag = BagProducao.query.get_or_404(bag_id)
        
        itens = ItemSeparadoProducao.query.options(
            joinedload(ItemSeparadoProducao.classificacao_grade),
            joinedload(ItemSeparadoProducao.ordem_producao)
        ).filter_by(bag_id=bag_id).all()
        
        resultado = [item.to_dict() for item in itens]
        return jsonify(resultado)
    except Exception as e:
        logger.error(f'Erro ao obter itens do bag {bag_id}: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/resumo', methods=['GET'])
@jwt_required()
def obter_resumo_estoque():
    """Resumo de estoque por categoria - dados de BAGS/OP (produção)"""
    try:
        # Verificar se usuário é admin ou gestor para retornar dados de preço
        current_user_id = get_jwt_identity()
        usuario = Usuario.query.get(current_user_id)
        
        # Verificar permissão (Admin, Gestor por tipo ou Perfil com nome Gestor)
        is_admin_or_gestor = False
        if usuario:
            is_tipo_ok = usuario.tipo in ['admin', 'gestor']
            is_perfil_ok = usuario.perfil and 'gestor' in usuario.perfil.nome.lower()
            is_admin_or_gestor = is_tipo_ok or is_perfil_ok
        
        # Calcular somatório por classificação/categoria
        # Filtra apenas bags ativos que contam como estoque
        bags_ativos = ['devolvido_estoque', 'cheio', 'aberto', 'enviado_refinaria']
        
        from sqlalchemy.orm import aliased
        from app.models import Fornecedor, Lote
        LotePai = aliased(Lote)
        
        # Query: Todos itens de bags ativos com suas classificações, e fornecedores dos lotes de origem
        resultados = db.session.query(
            ItemSeparadoProducao,
            ClassificacaoGrade,
            Lote,
            LotePai
        ).join(
            ClassificacaoGrade, ItemSeparadoProducao.classificacao_grade_id == ClassificacaoGrade.id
        ).join(
            BagProducao, ItemSeparadoProducao.bag_id == BagProducao.id
        ).outerjoin(
            Lote, ItemSeparadoProducao.entrada_estoque_id == Lote.id
        ).outerjoin(
            LotePai, Lote.lote_pai_id == LotePai.id
        ).filter(
            BagProducao.status.in_(bags_ativos)
        ).all()
        
        # Cache ClassificacaoGrade por nome para resolver categoria correta pelo nome do material
        # (a classificacao_grade_id salva no ItemSeparadoProducao pode ser genérica — PASSO 4 usa .first() por categoria)
        _cg_por_nome = {
            cg.nome.lower(): cg
            for cg in ClassificacaoGrade.query.filter_by(ativo=True).all()
        }

        # Estruturar resposta
        dados = {}
        for item, classif, lote_filho, lote_pai in resultados:
            # Busca classificação correta pelo nome do material (resolve erro de categoria em itens legados)
            cg_correto = _cg_por_nome.get((item.nome_item or '').lower())
            cat_key = (cg_correto.categoria if cg_correto else classif.categoria) or 'OUTROS'
            nome_classif = (cg_correto.nome if cg_correto else classif.nome) or ''
            if cat_key not in dados:
                dados[cat_key] = {
                    'categoria': cat_key,
                    'peso_total': 0.0,
                    'total_valor': 0.0,
                    'itens': []
                }
            
            peso = float(item.peso_kg or 0)
            valor = float(item.valor_estimado or item.custo_proporcional or 0)
            
            # Buscar fornecedor e verificar se o item veio do Estoque Geral (Preço Médio / Montante)
            is_estoque_geral = False
            fornecedores_consumidos = []
            if item.observacoes and item.observacoes.startswith('ESTOQUE_GERAL:'):
                is_estoque_geral = True
                fornecedor_nome = 'Montante dos Fornecedores'
                try:
                    meta_eg = json.loads(item.observacoes.replace('ESTOQUE_GERAL:', '', 1))
                    pm_salvo = float(meta_eg.get('pm_kg', 0))
                    fornecedores_consumidos = meta_eg.get('fornecedores_consumidos', [])
                    # Se valor não foi salvo ou ficou zerado, recalcular pelo preço médio
                    if valor <= 0 and pm_salvo > 0 and peso > 0:
                        valor = round(pm_salvo * peso, 2)
                except Exception as err:
                    logger.warning(f'⚠️ Erro ao interpretar metadados de ESTOQUE_GERAL no item {item.id}: {err}')
            elif lote_filho and lote_filho.fornecedor:
                fornecedor_nome = lote_filho.fornecedor.nome
            elif lote_pai and lote_pai.fornecedor:
                fornecedor_nome = lote_pai.fornecedor.nome
            elif item.observacoes and item.observacoes.startswith('Fornecedor:'):
                fornecedor_nome = item.observacoes.replace('Fornecedor: ', '').strip()
            else:
                fornecedor_nome = 'N/A'
            
            preco_kg = round(valor / peso, 2) if peso > 0 else 0.0
            
            dados[cat_key]['peso_total'] += peso
            dados[cat_key]['total_valor'] += valor
            
            # Item individual
            item_data = {
                'id': item.id,
                'nome': item.nome_item,
                'classificacao': nome_classif or classif.nome,
                'fornecedor': fornecedor_nome,
                'is_estoque_geral': is_estoque_geral,
                'fornecedores_consumidos': fornecedores_consumidos,
                'peso_kg': peso
            }
            
            if is_admin_or_gestor:
                item_data['media_preco'] = preco_kg
                item_data['total_valor'] = round(valor, 2)
            
            dados[cat_key]['itens'].append(item_data)
            
        # Ordenar e formatar para lista (Categoria > Maior Peso Total)
        lista_final = []
        # Ordenar categorias por peso total decrescente
        for cat_key in sorted(dados.keys(), key=lambda k: dados[k]['peso_total'], reverse=True):
            cat_data = dados[cat_key]
            # Ordenar itens por peso dentro da categoria
            cat_data['itens'].sort(key=lambda x: x['peso_kg'], reverse=True)
            
            # Normalizar nome categoria para exibição (Labels amigáveis)
            cat_lower = cat_key.lower()
            labels = {
                'high_grade': 'High Grade', 'high': 'High Grade',
                'mg1': 'MG1', 'mid_grade': 'MG1',
                'mg2': 'MG2',
                'low_grade': 'Low Grade', 'low': 'Low Grade',
                'residuo': 'Resíduo'
            }
            cat_data['categoria_label'] = labels.get(cat_lower, cat_key.replace('_', ' ').title())
            
            # Adicionar flag de admin/gestor e calcular média geral da categoria
            cat_data['show_prices'] = is_admin_or_gestor
            if is_admin_or_gestor:
                cat_data['media_geral'] = round(cat_data['total_valor'] / cat_data['peso_total'], 2) if cat_data['peso_total'] > 0 else 0.0
            else:
                cat_data['media_geral'] = 0.0
            
            lista_final.append(cat_data)
            
        return jsonify(lista_final)

    except Exception as e:
        logger.error(f'Erro ao obter resumo: {str(e)}')
        import traceback
        traceback.print_exc()
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/resumo-compra', methods=['GET'])
@jwt_required()
def obter_resumo_compra():
    """Resumo de compras - dados de OC aprovadas (materiais da tabela tipos-lote)"""
    try:
        # Verificar se usuário é admin ou gestor
        current_user_id = get_jwt_identity()
        usuario = Usuario.query.get(current_user_id)
        
        # Verificar permissão (Admin, Gestor por tipo ou Perfil com nome Gestor)
        is_admin_or_gestor = False
        if usuario:
            is_tipo_ok = usuario.tipo in ['admin', 'gestor']
            is_perfil_ok = usuario.perfil and 'gestor' in usuario.perfil.nome.lower()
            is_admin_or_gestor = is_tipo_ok or is_perfil_ok
        
        if not is_admin_or_gestor:
            return jsonify({'erro': 'Acesso não autorizado', 'show_tab': False}), 403
        
        from app.models import OrdemCompra, Solicitacao
        
        # Buscar itens de solicitações com OC aprovadas (ou qualquer status que indique compra efetivada)
        # Status de OC que indicam compra aprovada/efetivada
        oc_status_aprovados = ['aprovada', 'em_transporte', 'recebida', 'conferida', 'finalizada']
        
        # Query: agrupar por MaterialBase (materiais da tela tipos-lote)
        resultados = db.session.query(
            MaterialBase.id,
            MaterialBase.codigo,
            MaterialBase.nome,
            MaterialBase.classificacao,
            func.sum(ItemSolicitacao.peso_kg).label('peso_total'),
            func.sum(ItemSolicitacao.preco_por_kg_snapshot * ItemSolicitacao.peso_kg).label('valor_total')
        ).join(
            ItemSolicitacao.material
        ).join(
            ItemSolicitacao.solicitacao
        ).join(
            Solicitacao.ordem_compra
        ).filter(
            OrdemCompra.status.in_(oc_status_aprovados),
            ItemSolicitacao.preco_por_kg_snapshot.isnot(None),
            ItemSolicitacao.peso_kg > 0
        ).group_by(
            MaterialBase.id,
            MaterialBase.codigo,
            MaterialBase.nome,
            MaterialBase.classificacao
        ).order_by(
            MaterialBase.classificacao,
            MaterialBase.nome
        ).all()
        
        from app.models import FornecedorTabelaPrecos
        
        # Buscar soma dos preços ativos nas tabelas PROPRIAS DOS FORNECEDORES (FornecedorTabelaPrecos)
        # Dicionário: material_id -> soma_precos_fornecedores
        soma_precos_por_material = {}
        
        # Filtrar apenas fornecedores que têm pelo menos uma OC aprovada para o material
        precos_fornecedores = db.session.query(
            FornecedorTabelaPrecos.material_id,
            func.sum(FornecedorTabelaPrecos.preco_fornecedor)
        ).join(
            Fornecedor, Fornecedor.id == FornecedorTabelaPrecos.fornecedor_id
        ).join(
            Solicitacao, Solicitacao.fornecedor_id == Fornecedor.id
        ).join(
            OrdemCompra, OrdemCompra.solicitacao_id == Solicitacao.id
        ).join(
            ItemSolicitacao, ItemSolicitacao.solicitacao_id == Solicitacao.id
        ).filter(
            FornecedorTabelaPrecos.status == 'ativo',
            OrdemCompra.status.in_(oc_status_aprovados),
            ItemSolicitacao.material_id == FornecedorTabelaPrecos.material_id
        ).group_by(
            FornecedorTabelaPrecos.material_id
        ).distinct().all()
        
        soma_precos_por_material = {pid: float(soma or 0) for pid, soma in precos_fornecedores}

        # Estruturar por classificação (high, mg1, mg2, low)
        dados = {}
        for row in resultados:
            # Unpacking manual para robustez (evita ValueError se houver colunas extras)
            if len(row) < 6:
                continue
                
            mat_id = row[0]
            mat_codigo = row[1]
            mat_nome = row[2]
            mat_classif = row[3]
            peso = row[4]
            valor = row[5]
            cat_key = mat_classif.upper() if mat_classif else 'OUTROS'
            
            if cat_key not in dados:
                dados[cat_key] = {
                    'categoria': cat_key,
                    'peso_total': 0.0,
                    'total_valor': 0.0,
                    'materiais': []
                }
            
            p = float(peso or 0)
            v = float(valor or 0)
            
            # Cálculo "Média R$": (Valor Total Pago) / (Soma dos Preços das Tabelas de Fornecedor Ativas)
            soma_tabelas = soma_precos_por_material.get(mat_id, 0.0)
            
            # Se soma_tabelas for 0, media sera 0 para nao dar erro.
            if soma_tabelas > 0:
                media = round(v / soma_tabelas, 2)
            else:
                media = 0.0
            
            dados[cat_key]['peso_total'] += p
            dados[cat_key]['total_valor'] += v
            
            dados[cat_key]['materiais'].append({
                'id': mat_id,
                'codigo': mat_codigo,
                'nome': mat_nome,
                'peso': round(p, 2),
                'valor': round(v, 2),
                'media_preco': media,
                'media_real': round(v / p, 2) if p > 0 else 0.0,  # Média Real R$/kg (Valor / Peso)
                'soma_tabelas_debug': soma_tabelas
            })
        
        # Ordenar e formatar resposta
        lista_final = []
        # Ordem de prioridade: high > mg1 > mg2 > low
        ordem_categorias = ['HIGH', 'MG1', 'MG2', 'LOW', 'OUTROS']
        
        for cat_key in ordem_categorias:
            if cat_key in dados:
                item = dados[cat_key]
                # Ordenar materiais por peso dentro da categoria
                item['materiais'].sort(key=lambda x: x['peso'], reverse=True)
                
                # Labels amigáveis
                labels = {
                    'HIGH': 'High Grade',
                    'MG1': 'MG1',
                    'MG2': 'MG2',
                    'LOW': 'Low Grade'
                }
                item['categoria_label'] = labels.get(cat_key, cat_key.title())
                
                # Calcular média geral da categoria
                item['media_geral'] = round(item['total_valor'] / item['peso_total'], 2) if item['peso_total'] > 0 else 0.0
                item['show_prices'] = True
                
                lista_final.append(item)
        
        return jsonify({
            'show_tab': True,
            'dados': lista_final
        })

    except Exception as e:
        logger.error(f'Erro ao obter resumo de compras: {str(e)}')
        import traceback
        traceback.print_exc()
        return jsonify({'erro': str(e), 'show_tab': False}), 500


# ============================
# PRODUÇÃO - Enviar para Produção (novo fluxo)
# ============================

@bp.route('/producao/enviar', methods=['POST'])
@jwt_required()
def enviar_para_producao():
    """Envia sublote(s) para produção - muda status para em_producao e reserva"""
    try:
        data = request.get_json()
        sublote_ids = data.get('sublote_ids', [])
        
        if not sublote_ids:
            return jsonify({'erro': 'Nenhum sublote selecionado'}), 400
        
        current_user_id = get_jwt_identity()
        sublotes_enviados = []
        
        for sid in sublote_ids:
            sublote = Lote.query.filter_by(id=sid).with_for_update().first()
            if not sublote:
                continue
            if sublote.status == 'em_producao':
                continue

            sublote.status = 'em_producao'
            sublote.reservado = True
            sublote.reservado_para = 'Produção'
            sublote.reservado_por_id = current_user_id
            sublote.reservado_em = now_brasilia()
            sublotes_enviados.append(sublote.numero_lote)
        
        db.session.commit()
        
        return jsonify({
            'sucesso': True,
            'mensagem': f'{len(sublotes_enviados)} material(is) enviado(s) para produção',
            'sublotes': sublotes_enviados
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao enviar para produção: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/producao/sublote/<int:sublote_id>', methods=['GET'])
@jwt_required()
def obter_detalhes_producao(sublote_id):
    """Obtém detalhes de um sublote em produção para o modal"""
    try:
        sublote = Lote.query.options(
            joinedload(Lote.tipo_lote),
            joinedload(Lote.fornecedor),
            joinedload(Lote.lote_pai)
        ).get_or_404(sublote_id)
        
        peso_original = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
        
        # Buscar itens já separados deste sublote (APENAS os da produção atual - sem bag)
        itens_separados = ItemSeparadoProducao.query.filter_by(
            entrada_estoque_id=sublote_id
        ).filter(
            ItemSeparadoProducao.bag_id.is_(None)
        ).all()
        
        peso_separado = sum(float(i.peso_kg or 0) for i in itens_separados)
        peso_restante = peso_original - peso_separado
        
        # Nome do material
        nome_material = 'Material'
        if sublote.observacoes:
            if sublote.observacoes.startswith('MATERIAL:'):
                nome_material = sublote.observacoes.split('|')[0].replace('MATERIAL:', '').strip()
            elif sublote.observacoes.startswith('MATERIAL_MANUAL:'):
                nome_material = sublote.observacoes.split('|')[0].replace('MATERIAL_MANUAL:', '').strip()
        elif sublote.tipo_lote:
            nome_material = sublote.tipo_lote.nome
        
        # Calcular valor/kg originais (da OC)
        valor_por_kg = 0
        valor_total_lote = float(sublote.valor_total or 0)
        if valor_total_lote > 0 and peso_original > 0:
            valor_por_kg = valor_total_lote / peso_original
        else:
            # Tentar de itens da solicitação
            if sublote.lote_pai and sublote.lote_pai.solicitacao_origem_id:
                itens_solic = ItemSolicitacao.query.filter_by(
                    solicitacao_id=sublote.lote_pai.solicitacao_origem_id,
                ).all()
                if itens_solic:
                    total_val = sum(float(i.valor_calculado or 0) for i in itens_solic)
                    total_peso = sum(float(i.peso_kg or 0) for i in itens_solic)
                    if total_peso > 0:
                        valor_por_kg = total_val / total_peso
        
        # Listar itens já separados
        itens_data = []
        for item in itens_separados:
            itens_data.append({
                'id': item.id,
                'nome_item': item.nome_item,
                'peso_kg': float(item.peso_kg),
                'classificacao_nome': item.classificacao_grade.nome if item.classificacao_grade else 'N/A',
                'classificacao_categoria': item.classificacao_grade.categoria if item.classificacao_grade else 'N/A',
                'valor_estimado': float(item.valor_estimado or 0),
                'data_separacao': item.data_separacao.isoformat() if item.data_separacao else None,
                'observacoes': item.observacoes
            })
        
        return jsonify({
            'sublote_id': sublote.id,
            'numero_lote': sublote.numero_lote,
            'nome_material': nome_material,
            'fornecedor_nome': sublote.fornecedor.nome if sublote.fornecedor else 'N/A',
            'peso_original': round(peso_original, 3),
            'peso_separado': round(peso_separado, 3),
            'peso_restante': round(max(0, peso_restante), 3),
            'valor_por_kg': round(valor_por_kg, 2),
            'valor_total_lote': round(valor_total_lote, 2),
            'status': sublote.status,
            'itens_separados': itens_data,
            'total_itens': len(itens_data)
        })
    except Exception as e:
        logger.error(f'Erro ao obter detalhes produção sublote {sublote_id}: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/producao/sublote/<int:sublote_id>/adicionar-item', methods=['POST'])
@jwt_required()
def adicionar_item_separado(sublote_id):
    """Adiciona um item separado (quebrando material em partes)"""
    try:
        sublote = Lote.query.get_or_404(sublote_id)
        data = request.get_json()
        
        nome_item = data.get('nome_item', '').strip()
        peso_kg = float(data.get('peso_kg', 0))
        classificacao_id = data.get('classificacao_id')
        preco_kg = float(data.get('preco_kg', 0))
        observacoes = data.get('observacoes', '')
        
        if not nome_item:
            return jsonify({'erro': 'Nome do material é obrigatório'}), 400
        if peso_kg <= 0:
            return jsonify({'erro': 'Peso deve ser maior que zero'}), 400
        if not classificacao_id:
            return jsonify({'erro': 'Classificação é obrigatória'}), 400
        
        # Verificar peso disponível
        # Apenas contar itens que NÃO estão em bags (itens sendo separados na produção)
        # Itens já enviados para bags foram processados por outra rota e não devem contar aqui
        itens_existentes = ItemSeparadoProducao.query.filter(
            ItemSeparadoProducao.entrada_estoque_id == sublote_id,
            ItemSeparadoProducao.bag_id.is_(None)
        ).all()
        peso_ja_separado = sum(float(i.peso_kg or 0) for i in itens_existentes)
        peso_original = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
        peso_restante = peso_original - peso_ja_separado
        
        if peso_kg > peso_restante + 0.01:  # margem de arredondamento
            return jsonify({'erro': f'Peso excede o disponível ({peso_restante:.3f} kg)'}), 400
        
        # Verificar classificação
        classificacao = ClassificacaoGrade.query.get(classificacao_id)
        if not classificacao:
            return jsonify({'erro': 'Classificação não encontrada'}), 400
        
        current_user_id = get_jwt_identity()
        
        # Criar item separado
        novo_item = ItemSeparadoProducao(
            classificacao_grade_id=classificacao_id,
            nome_item=nome_item,
            peso_kg=peso_kg,
            quantidade=1,
            valor_estimado=round(preco_kg * peso_kg, 2),
            custo_proporcional=round(preco_kg * peso_kg, 2),
            separado_por_id=current_user_id,
            data_separacao=now_brasilia(),
            observacoes=observacoes,
            entrada_estoque_id=sublote_id
        )
        db.session.add(novo_item)
        
        # Salvar nome do material para autocomplete futuro
        # (Classificações de grade já servem este propósito)
        
        db.session.commit()
        
        # Recalcular restante
        peso_ja_separado += peso_kg
        novo_restante = peso_original - peso_ja_separado
        
        return jsonify({
            'sucesso': True,
            'item': novo_item.to_dict(),
            'peso_separado_total': round(peso_ja_separado, 3),
            'peso_restante': round(max(0, novo_restante), 3)
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao adicionar item separado: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/producao/sublote/<int:sublote_id>/remover-item/<int:item_id>', methods=['DELETE'])
@jwt_required()
def remover_item_separado(sublote_id, item_id):
    """Remove um item separado"""
    try:
        item = ItemSeparadoProducao.query.filter_by(
            id=item_id,
            entrada_estoque_id=sublote_id
        ).first_or_404()
        
        db.session.delete(item)
        db.session.commit()
        
        return jsonify({'sucesso': True, 'mensagem': 'Item removido'})
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao remover item separado: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/producao/sublote/<int:sublote_id>/devolver-estoque', methods=['POST'])
@jwt_required()
def devolver_sublote_estoque(sublote_id):
    """Devolve material restante ao estoque e finaliza a produção do sublote"""
    try:
        sublote = Lote.query.get_or_404(sublote_id)
        
        # Calcular pesos - APENAS itens do modal de produção (sem bag)
        # Itens já enviados para bags NÃO devem ser contados nem duplicados
        itens_separados = ItemSeparadoProducao.query.filter(
            ItemSeparadoProducao.entrada_estoque_id == sublote_id,
            ItemSeparadoProducao.bag_id.is_(None)
        ).all()
        peso_separado = sum(float(i.peso_kg or 0) for i in itens_separados)
        peso_original = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
        peso_restante = peso_original - peso_separado
        
        if peso_separado <= 0:
            # Nada foi separado, apenas devolver ao estoque
            sublote.status = 'em_estoque'
            sublote.reservado = False
            sublote.reservado_para = None
            sublote.reservado_por_id = None
            sublote.reservado_em = None
            db.session.commit()
            return jsonify({
                'sucesso': True,
                'mensagem': 'Material devolvido ao estoque sem separação',
                'peso_devolvido': round(peso_original, 3)
            })
        
        if peso_restante > 0.01:
            # Atualizar peso do sublote original com o que resta
            sublote.peso_liquido = peso_restante
            sublote.peso_total_kg = peso_restante
            sublote.status = 'em_estoque'
            sublote.reservado = False
            sublote.reservado_para = None
            sublote.reservado_por_id = None
            sublote.reservado_em = None
            
            # Recalcular valor proporcional do que ficou
            valor_total_original = float(sublote.valor_total or 0)
            if valor_total_original > 0 and peso_original > 0:
                sublote.valor_total = round((peso_restante / peso_original) * valor_total_original, 2)
            
            mensagem = f'Devolvido {peso_restante:.3f} kg ao estoque. {peso_separado:.3f} kg separado(s).'
        else:
            # Todo material foi separado - sublote "desaparece" (muda status)
            sublote.status = 'processado'
            sublote.reservado = False
            sublote.reservado_para = None
            sublote.reservado_por_id = None
            sublote.reservado_em = None
            sublote.peso_liquido = 0
            sublote.peso_total_kg = 0
            mensagem = f'Todo material ({peso_separado:.3f} kg) foi separado. Lote finalizado.'
        
        # Criar novos sublotes para itens separados (como novos materiais no estoque)
        lote_pai = sublote.lote_pai or sublote
        novos_sublotes = []
        
        from app.utils.sequence import gerar_numero_lote_uuid_com_lock

        for item in itens_separados:
            novo_sublote = Lote(
                fornecedor_id=sublote.fornecedor_id,
                tipo_lote_id=sublote.tipo_lote_id,
                solicitacao_origem_id=sublote.solicitacao_origem_id or (lote_pai.solicitacao_origem_id if lote_pai != sublote else None),
                oc_id=sublote.oc_id or (lote_pai.oc_id if lote_pai != sublote else None),
                peso_bruto_recebido=float(item.peso_kg),
                peso_liquido=float(item.peso_kg),
                peso_total_kg=float(item.peso_kg),
                valor_total=float(item.valor_estimado or 0),
                quantidade_itens=1,
                status='criado_separacao',
                lote_pai_id=lote_pai.id,
                observacoes=f"MATERIAL:{item.nome_item}|CLASSIFICACAO:{item.classificacao_grade.nome if item.classificacao_grade else 'N/A'}|PRECO_KG:{float(item.valor_estimado or 0) / float(item.peso_kg) if float(item.peso_kg) > 0 else 0:.2f}",
                classificacao_predominante=item.classificacao_grade.categoria if item.classificacao_grade else None,
                data_criacao=now_brasilia()
            )
            gerar_numero_lote_uuid_com_lock(novo_sublote)
            novos_sublotes.append(novo_sublote)
            
            # Remover o item temporário da separação pois ele agora se tornou um Lote real no estoque
            db.session.delete(item)
        
        db.session.commit()
        
        return jsonify({
            'sucesso': True,
            'mensagem': mensagem,
            'peso_devolvido': round(max(0, peso_restante), 3),
            'peso_separado': round(peso_separado, 3),
            'novos_sublotes': [{'id': s.id, 'numero_lote': s.numero_lote} for s in novos_sublotes]
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao devolver sublote {sublote_id} ao estoque: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/producao/em-separacao', methods=['GET'])
@jwt_required()
def listar_em_separacao():
    """Lista materiais em processo de separação (para admin panel)"""
    try:
        lotes_em_producao = Lote.query.options(
            joinedload(Lote.tipo_lote),
            joinedload(Lote.fornecedor),
            joinedload(Lote.lote_pai)
        ).filter(
            Lote.status == 'em_producao'
        ).order_by(Lote.reservado_em.desc()).all()
        
        resultado = []
        for lote in lotes_em_producao:
            peso_original = float(lote.peso_liquido or lote.peso_total_kg or 0)
            
            # Contar itens separados (apenas os sem bag - mesmos da produção modal)
            itens = ItemSeparadoProducao.query.filter(
                ItemSeparadoProducao.entrada_estoque_id == lote.id,
                ItemSeparadoProducao.bag_id.is_(None)
            ).all()
            peso_separado = sum(float(i.peso_kg or 0) for i in itens)
            
            nome_material = 'Material'
            if lote.observacoes:
                if lote.observacoes.startswith('MATERIAL:'):
                    nome_material = lote.observacoes.split('|')[0].replace('MATERIAL:', '').strip()
                elif lote.observacoes.startswith('MATERIAL_MANUAL:'):
                    nome_material = lote.observacoes.split('|')[0].replace('MATERIAL_MANUAL:', '').strip()
            elif lote.tipo_lote:
                nome_material = lote.tipo_lote.nome
            
            resultado.append({
                'id': lote.id,
                'numero_lote': lote.numero_lote,
                'nome_material': nome_material,
                'fornecedor_nome': lote.fornecedor.nome if lote.fornecedor else 'N/A',
                'peso_original': round(peso_original, 2),
                'peso_separado': round(peso_separado, 2),
                'peso_restante': round(max(0, peso_original - peso_separado), 2),
                'quantidade_itens': len(itens),
                'status': lote.status,
                'reservado_em': lote.reservado_em.isoformat() if lote.reservado_em else None,
                'data_criacao': lote.data_criacao.isoformat() if lote.data_criacao else None
            })
        
        return jsonify(resultado)
    except Exception as e:
        logger.error(f'Erro ao listar materiais em separação: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/classificacoes/autocomplete', methods=['GET'])
@jwt_required()
def autocomplete_classificacoes():
    """Lista classificações para autocomplete no modal de produção"""
    try:
        # Garantir que as 4 categorias fixas existam
        categorias_obrigatorias = [
            {'nome': 'High Grade', 'categoria': 'HIGH_GRADE'},
            {'nome': 'Low Grade', 'categoria': 'LOW_GRADE'},
            {'nome': 'MG1', 'categoria': 'MG1'},
            {'nome': 'MG2', 'categoria': 'MG2'},
        ]
        
        for cat_info in categorias_obrigatorias:
            existe = ClassificacaoGrade.query.filter_by(
                categoria=cat_info['categoria'], ativo=True
            ).first()
            if not existe:
                nova = ClassificacaoGrade(
                    nome=cat_info['nome'],
                    categoria=cat_info['categoria'],
                    ativo=True,
                    data_cadastro=now_brasilia()
                )
                db.session.add(nova)
        
        db.session.commit()
        
        classificacoes = ClassificacaoGrade.query.filter_by(ativo=True).order_by(
            ClassificacaoGrade.categoria,
            ClassificacaoGrade.nome
        ).all()
        
        return jsonify([{
            'id': c.id,
            'nome': c.nome,
            'categoria': c.categoria,
            'preco_estimado_kg': float(c.preco_estimado_kg) if c.preco_estimado_kg else 0
        } for c in classificacoes])
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao listar classificações: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


# ============================
# BAGS - Novo fluxo
# ============================

@bp.route('/bags/criar', methods=['POST'])
@jwt_required()
def criar_bag():
    """Cria um novo bag"""
    try:
        data = request.get_json()
        nome = data.get('nome', '').strip()
        classificacao_id = data.get('classificacao_id')
        
        current_user_id = get_jwt_identity()
        
        # Se não informou classificação, usar a primeira HIGH_GRADE por padrão
        if not classificacao_id:
            classif = ClassificacaoGrade.query.filter_by(categoria='HIGH_GRADE', ativo=True).first()
            if classif:
                classificacao_id = classif.id
            else:
                classif = ClassificacaoGrade.query.filter_by(ativo=True).first()
                classificacao_id = classif.id if classif else None
        
        if not classificacao_id:
            return jsonify({'erro': 'Nenhuma classificação disponível'}), 400
        
        classif = ClassificacaoGrade.query.get(classificacao_id)
        
        # Gerar código
        codigo = BagProducao.gerar_codigo_bag(nome or classif.nome)
        
        nova_bag = BagProducao(
            codigo=codigo,
            classificacao_grade_id=classificacao_id,
            peso_acumulado=0,
            quantidade_itens=0,
            status='aberto',
            criado_por_id=current_user_id,
            categoria_manual=nome if nome else None,
            data_criacao=now_brasilia()
        )
        db.session.add(nova_bag)
        db.session.commit()
        
        return jsonify({
            'sucesso': True,
            'bag': nova_bag.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao criar bag: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/<int:bag_id>/volumes', methods=['PATCH'])
@jwt_required()
def atualizar_volumes_bag(bag_id):
    """Atualiza o total de volumes físicos do bag"""
    try:
        bag = BagProducao.query.get_or_404(bag_id)
        data = request.get_json()
        total_volumes = data.get('total_volumes')
        if total_volumes is not None:
            try:
                bag.total_volumes = int(total_volumes) if total_volumes != '' else None
            except (ValueError, TypeError):
                return jsonify({'erro': 'total_volumes deve ser um número inteiro'}), 400
        db.session.commit()
        return jsonify({'ok': True, 'total_volumes': bag.total_volumes})
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao atualizar volumes do bag {bag_id}: {str(e)}')
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/abertos', methods=['GET'])
@jwt_required()
def listar_bags_abertos():
    """Lista bags abertos para seleção"""
    try:
        bags = BagProducao.query.options(
            joinedload(BagProducao.classificacao_grade)
        ).filter(
            BagProducao.status == 'aberto'
        ).order_by(BagProducao.data_criacao.desc()).all()
        
        return jsonify([{
            'id': b.id,
            'codigo': b.codigo,
            'classificacao_nome': b.classificacao_grade.nome if b.classificacao_grade else 'N/A',
            'categoria': b.classificacao_grade.categoria if b.classificacao_grade else 'N/A',
            'peso_acumulado': float(b.peso_acumulado or 0),
            'quantidade_itens': b.quantidade_itens or 0,
            'categoria_manual': b.categoria_manual,
            'data_criacao': b.data_criacao.isoformat() if b.data_criacao else None
        } for b in bags])
    except Exception as e:
        logger.error(f'Erro ao listar bags abertos: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/adicionar-materiais', methods=['POST'])
@jwt_required()
def adicionar_materiais_bag():
    """Adiciona materiais selecionados a um bag (com suporte a quantidades parciais)"""
    try:
        data = request.get_json()
        bag_id = data.get('bag_id')
        materiais = data.get('materiais', [])  # [{sublote_id, peso_enviar}]
        
        if not bag_id:
            return jsonify({'erro': 'Bag não selecionado'}), 400
        if not materiais:
            return jsonify({'erro': 'Nenhum material selecionado'}), 400
        
        bag = BagProducao.query.get_or_404(bag_id)
        
        if bag.status != 'aberto':
            return jsonify({'erro': 'Este bag está fechado e não aceita mais materiais'}), 400
        
        current_user_id = get_jwt_identity()
        total_peso_adicionado = 0
        total_itens_adicionados = 0
        
        for mat in materiais:
            sublote_id = mat.get('sublote_id')
            peso_enviar = float(mat.get('peso_enviar', 0))
            
            if not sublote_id or peso_enviar <= 0:
                continue
            
            sublote = Lote.query.get(sublote_id)
            if not sublote:
                continue
            
            peso_atual = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
            
            if peso_enviar > peso_atual + 0.01:
                continue  # Skip if requested more than available
            
            # Extrair info do material
            nome_material = 'Material'
            preco_kg = 0
            classificacao_categoria = None
            
            if sublote.observacoes:
                partes = sublote.observacoes.split('|')
                for parte in partes:
                    if parte.startswith('MATERIAL:') or parte.startswith('MATERIAL_MANUAL:'):
                        nome_material = parte.replace('MATERIAL_MANUAL:', '').replace('MATERIAL:', '').strip()
                    elif parte.startswith('PRECO_KG:'):
                        try:
                            preco_kg = float(parte.replace('PRECO_KG:', '').strip())
                        except:
                            pass
                    elif parte.startswith('CLASSIFICACAO:'):
                        classificacao_categoria = parte.replace('CLASSIFICACAO:', '').strip()
            elif sublote.tipo_lote:
                nome_material = sublote.tipo_lote.nome
            
            # Calcular preço por kg se não veio das observações
            if preco_kg <= 0:
                preco_kg = _calcular_preco_kg_sublote(sublote)
            
            # Determinar classificação correta do item baseada no sublote
            item_classificacao_id = bag.classificacao_grade_id  # fallback

            # Prioridade 0: buscar pelo nome do material (mais preciso que busca por categoria)
            if nome_material and nome_material != 'Material':
                classif_por_nome = ClassificacaoGrade.query.filter(
                    func.lower(ClassificacaoGrade.nome) == func.lower(nome_material),
                    ClassificacaoGrade.ativo == True
                ).first()
                if classif_por_nome:
                    item_classificacao_id = classif_por_nome.id

            # Prioridade 1: classificacao_predominante do sublote (fallback por categoria)
            if item_classificacao_id == bag.classificacao_grade_id and sublote.classificacao_predominante:
                classif_match = ClassificacaoGrade.query.filter(
                    func.lower(ClassificacaoGrade.categoria) == sublote.classificacao_predominante.lower(),
                    ClassificacaoGrade.ativo == True
                ).first()
                if classif_match:
                    item_classificacao_id = classif_match.id
            
            # Prioridade 2: CLASSIFICACAO nas observações do sublote
            if item_classificacao_id == bag.classificacao_grade_id and classificacao_categoria:
                classif_match = ClassificacaoGrade.query.filter(
                    func.lower(ClassificacaoGrade.nome) == classificacao_categoria.lower(),
                    ClassificacaoGrade.ativo == True
                ).first()
                if not classif_match:
                    classif_match = ClassificacaoGrade.query.filter(
                        func.lower(ClassificacaoGrade.categoria).like(f'%{classificacao_categoria.lower()}%'),
                        ClassificacaoGrade.ativo == True
                    ).first()
                if classif_match:
                    item_classificacao_id = classif_match.id
            
            # Criar item no bag
            novo_item = ItemSeparadoProducao(
                classificacao_grade_id=item_classificacao_id,
                nome_item=nome_material,
                peso_kg=peso_enviar,
                quantidade=1,
                valor_estimado=round(preco_kg * peso_enviar, 2),
                custo_proporcional=round(preco_kg * peso_enviar, 2),
                separado_por_id=current_user_id,
                data_separacao=now_brasilia(),
                bag_id=bag_id,
                entrada_estoque_id=sublote_id,
                observacoes=f"Fornecedor: {sublote.fornecedor.nome if sublote.fornecedor else 'N/A'}"
            )
            db.session.add(novo_item)
            
            # Atualizar sublote
            if abs(peso_enviar - peso_atual) < 0.01:
                # Todo material enviado - sublote "desaparece"
                sublote.status = 'processado'
                sublote.peso_liquido = 0
                sublote.peso_total_kg = 0
            else:
                # Parcial - reduzir peso
                novo_peso = peso_atual - peso_enviar
                sublote.peso_liquido = novo_peso
                sublote.peso_total_kg = novo_peso
                
                # Recalcular valor proporcional
                valor_total_original = float(sublote.valor_total or 0)
                if valor_total_original > 0 and peso_atual > 0:
                    sublote.valor_total = round((novo_peso / peso_atual) * valor_total_original, 2)
            
            total_peso_adicionado += peso_enviar
            total_itens_adicionados += 1
        
        # Atualizar bag
        bag.peso_acumulado = float(bag.peso_acumulado or 0) + total_peso_adicionado
        bag.quantidade_itens = (bag.quantidade_itens or 0) + total_itens_adicionados
        bag.data_atualizacao = now_brasilia()
        
        db.session.commit()
        
        return jsonify({
            'sucesso': True,
            'mensagem': f'{total_itens_adicionados} material(is) adicionado(s) ao bag',
            'peso_adicionado': round(total_peso_adicionado, 3),
            'bag': bag.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao adicionar materiais ao bag: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/<int:bag_id>/fechar', methods=['POST'])
@jwt_required()
def fechar_bag(bag_id):
    """
    Finaliza/fecha um bag, impedindo novas adições e gerando número de ordem de exportação.

    Regras de Negócio - Finalização:
    1. Só permite fechar bags com status 'aberto'.
    2. Exige ao menos 1 item com peso > 0 cadastrado no bag.
    3. Gera ordem_exportacao sequencial diária no formato YYYY-MM-DD-XXXX.
       Usa parsing seguro com regex para evitar ValueError em dados legados ou formatos
       inesperados (ex: split('-')[-1] quebrava com valores como '2026-10-12-extra-texto').
    4. Garante unicidade da ordem_exportacao mesmo em condições de concorrência.
    5. Recalcula e consolida peso_acumulado com base nos itens reais antes de fechar.
    6. Operação atômica: rollback total em qualquer falha.
    """
    import re as _re
    try:
        bag = BagProducao.query.get_or_404(bag_id)

        # ---- 1. Validação de status ----
        if bag.status != 'aberto':
            return jsonify({
                'erro': 'Bag já está finalizado ou foi enviado para refinaria. '
                        'Reabra-o antes de finalizar novamente.'
            }), 400

        # ---- 2. Validação de conteúdo: exige itens com peso real ----
        itens = ItemSeparadoProducao.query.filter_by(bag_id=bag_id).all()
        if not itens:
            return jsonify({
                'erro': 'Não é possível finalizar um bag sem materiais. '
                        'Adicione ao menos um item via Estoque Geral antes de fechar.'
            }), 400

        peso_total_itens = sum(float(i.peso_kg or 0) for i in itens)
        if peso_total_itens <= 0.001:
            return jsonify({
                'erro': 'Não é possível finalizar um bag com peso total zerado. '
                        'Verifique os itens cadastrados.'
            }), 400

        # ---- 3. Geração segura da ordem_exportacao sequencial diária ----
        # Formato: YYYY-MM-DD-XXXX  (ex: 2026-10-12-0001)
        hoje_br = now_brasilia()
        prefixo_dia = hoje_br.strftime('%Y-%m-%d-')

        # Busca a maior sequência já existente para este dia (excluindo o próprio bag)
        ultima_ordem = BagProducao.query.filter(
            BagProducao.ordem_exportacao.like(f'{prefixo_dia}%'),
            BagProducao.id != bag_id
        ).order_by(BagProducao.ordem_exportacao.desc()).first()

        seq = 1
        if ultima_ordem and ultima_ordem.ordem_exportacao:
            # Parsing seguro com regex — captura apenas os dígitos no final da string
            # Evita ValueError quando o campo tem formatos legados ou dados corrompidos
            match = _re.search(r'-(\d+)\s*$', ultima_ordem.ordem_exportacao)
            if match:
                try:
                    seq = int(match.group(1)) + 1
                except (ValueError, TypeError):
                    seq = 1  # fallback seguro

        ordem_ex = f"{prefixo_dia}{seq:04d}"

        # Garantia de unicidade: protege contra race condition incrementando até valor único
        tentativas = 0
        while tentativas < 200:
            conflito = BagProducao.query.filter(
                BagProducao.ordem_exportacao == ordem_ex,
                BagProducao.id != bag_id
            ).first()
            if not conflito:
                break
            seq += 1
            ordem_ex = f"{prefixo_dia}{seq:04d}"
            tentativas += 1

        # ---- 4. Consolidar totais reais do bag com base nos itens ----
        peso_consolidado = round(peso_total_itens, 4)
        valor_consolidado = round(
            sum(float(i.valor_estimado or i.custo_proporcional or 0) for i in itens), 2
        )

        # ---- 5. Efetivar o fechamento ----
        bag.status = 'cheio'
        bag.ordem_exportacao = ordem_ex
        bag.peso_acumulado = peso_consolidado
        bag.data_atualizacao = now_brasilia()

        db.session.commit()

        logger.info(
            f'✅ Bag #{bag_id} finalizado | Ordem: {ordem_ex} | '
            f'Peso: {peso_consolidado:.3f} kg | Valor: R${valor_consolidado:.2f} | '
            f'Itens: {len(itens)}'
        )

        return jsonify({
            'sucesso': True,
            'mensagem': f'Bag finalizado com sucesso! Ordem de exportação: {ordem_ex}',
            'bag': bag.to_dict(),
            'resumo': {
                'ordem_exportacao': ordem_ex,
                'peso_total_kg': peso_consolidado,
                'valor_total': valor_consolidado,
                'quantidade_itens': len(itens)
            }
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'❌ Erro ao fechar bag {bag_id}: {str(e)}', exc_info=True)
        return jsonify({'erro': f'Erro interno ao finalizar bag: {str(e)}'}), 500


@bp.route('/bags/<int:bag_id>/reabrir', methods=['POST'])
@jwt_required()
def reabrir_bag(bag_id):
    """Reabre um bag fechado/devolvido ao estoque e limpa informações de exportação/rastreio"""
    try:
        bag = BagProducao.query.get_or_404(bag_id)
        
        if bag.status == 'aberto':
            return jsonify({'erro': 'Bag já está aberto'}), 400
            
        bag.status = 'aberto'
        bag.ordem_exportacao = None
        bag.numero_remessa = None
        bag.data_envio_refinaria = None
        bag.enviado_por_id = None
        bag.data_atualizacao = now_brasilia()
        
        db.session.commit()
        
        return jsonify({
            'sucesso': True, 
            'mensagem': 'Bag reaberto com sucesso. Você pode adicionar/remover itens novamente.',
            'bag': bag.to_dict()
        })
    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao reabrir bag {bag_id}: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/bags/<int:bag_id>/expedir', methods=['POST'])
@jwt_required()
def expedir_bag(bag_id):
    """
    Marca um bag como 'expedido' — saiu fisicamente do estoque para exportação.
    Só é possível expedir bags com status 'cheio'.
    Cria registro em MovimentacaoBag para auditoria.
    """
    try:
        bag = BagProducao.query.get_or_404(bag_id)

        if bag.status != 'cheio':
            return jsonify({'erro': 'Apenas bags com status "cheio" podem ser expedidos'}), 400

        usuario_id = get_jwt_identity()
        data = request.get_json() or {}
        observacoes = data.get('observacoes')

        mov = MovimentacaoBag(
            bag_id=bag.id,
            tipo='SAIDA_EXPORTACAO',
            status_anterior=bag.status,
            status_novo='expedido',
            ordem_exportacao=bag.ordem_exportacao,
            peso_kg=bag.peso_acumulado,
            usuario_id=usuario_id,
            observacoes=observacoes,
        )
        db.session.add(mov)

        bag.status = 'expedido'
        bag.data_atualizacao = now_brasilia()

        db.session.commit()

        logger.info(f'Bag #{bag_id} expedido | Ordem: {bag.ordem_exportacao} | Peso: {bag.peso_acumulado} kg')

        return jsonify({
            'sucesso': True,
            'mensagem': f'Bag {bag.codigo} expedido com sucesso.',
            'bag': bag.to_dict()
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao expedir bag {bag_id}: {str(e)}', exc_info=True)
        return jsonify({'erro': 'Erro interno ao expedir bag'}), 500


@bp.route('/bags/<int:bag_id>/estorno-expedicao', methods=['POST'])
@jwt_required()
def estornar_expedicao_bag(bag_id):
    """
    (Admin) Estorna a expedição de um bag, devolvendo-o ao status 'cheio'.
    Cria registro de ESTORNO em MovimentacaoBag.
    """
    try:
        usuario_id = get_jwt_identity()
        usuario = Usuario.query.get(usuario_id)
        if not usuario or usuario.perfil not in ('admin', 'gerente'):
            return jsonify({'erro': 'Permissão insuficiente. Apenas admin/gerente pode estornar expedição'}), 403

        bag = BagProducao.query.get_or_404(bag_id)

        if bag.status != 'expedido':
            return jsonify({'erro': 'Apenas bags com status "expedido" podem ter expedição estornada'}), 400

        data = request.get_json() or {}
        observacoes = data.get('observacoes', 'Estorno solicitado por admin')

        mov = MovimentacaoBag(
            bag_id=bag.id,
            tipo='ESTORNO_EXPEDICAO',
            status_anterior='expedido',
            status_novo='cheio',
            ordem_exportacao=bag.ordem_exportacao,
            peso_kg=bag.peso_acumulado,
            usuario_id=usuario_id,
            observacoes=observacoes,
        )
        db.session.add(mov)

        bag.status = 'cheio'
        bag.data_atualizacao = now_brasilia()

        db.session.commit()

        logger.info(f'Bag #{bag_id} — expedição estornada por usuario {usuario_id}')

        return jsonify({
            'sucesso': True,
            'mensagem': f'Expedição do bag {bag.codigo} estornada com sucesso.',
            'bag': bag.to_dict()
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao estornar expedição bag {bag_id}: {str(e)}', exc_info=True)
        return jsonify({'erro': 'Erro interno ao estornar expedição'}), 500


@bp.route('/bags/<int:bag_id>', methods=['DELETE'])
@jwt_required()
def excluir_bag(bag_id):
    """
    Exclui um bag e devolve TODOS os seus materiais ao Estoque Ativo.

    Regra de Negócio - Estorno Total Atômico:
    Toda a operação ocorre em uma única transação. Para cada item do bag:
    1. Se foi adicionado via Estoque Geral (preço médio), usa _estornar_item_estoque_geral()
       que lê o mapa de consumo serializado (ESTOQUE_GERAL:{...}) e restaura cada sublote
       de origem com peso e valor exatos — reversão matematicamente perfeita.
    2. Se foi adicionado pela via legada (sublote único via entrada_estoque_id),
       devolve peso e valor ao sublote de origem diretamente.
    3. Sublotes que estavam com status='processado' (peso=0) voltam para 'em_estoque'.
    4. Em qualquer falha: rollback completo — nenhum dado fica em estado inconsistente.
    """
    try:
        bag = BagProducao.query.get_or_404(bag_id)
        bag_codigo = bag.codigo  # Salvar antes de deletar para o log

        # Buscar todos os itens do bag
        itens = ItemSeparadoProducao.query.filter_by(bag_id=bag_id).all()

        itens_estornados = 0
        peso_total_estornado = 0.0
        valor_total_estornado = 0.0
        erros_estorno = []

        for item in itens:
            peso_item = float(item.peso_kg or 0)
            valor_item = float(item.valor_estimado or item.custo_proporcional or 0)

            # ---- Tentativa 1: Estorno via mapa de consumo (Estoque Geral / Preço Médio) ----
            estorno_ok = _estornar_item_estoque_geral(item)

            if not estorno_ok:
                # ---- Tentativa 2: Lógica legada — devolver ao sublote único de origem ----
                if item.entrada_estoque_id:
                    sublote = Lote.query.get(item.entrada_estoque_id)
                    if sublote:
                        novo_peso = float(sublote.peso_liquido or sublote.peso_total_kg or 0) + peso_item

                        # Reativar sublote se estava zerado/processado
                        if sublote.status == 'processado':
                            sublote.status = 'em_estoque'

                        sublote.peso_liquido = novo_peso
                        sublote.peso_total_kg = novo_peso

                        # Restaurar valor proporcional
                        preco_kg_item = valor_item / peso_item if peso_item > 0 else 0
                        sublote.valor_total = float(sublote.valor_total or 0) + (preco_kg_item * peso_item)
                        estorno_ok = True
                    else:
                        erros_estorno.append(
                            f'Sublote ID={item.entrada_estoque_id} não encontrado para item ID={item.id}'
                        )
                else:
                    # Item sem rastreabilidade — apenas registrar aviso
                    logger.warning(
                        f'⚠️ Item #{item.id} ({item.nome_item}) sem mapa de consumo e sem '
                        f'entrada_estoque_id — não foi possível estornar ao estoque.'
                    )

            if estorno_ok:
                itens_estornados += 1
                peso_total_estornado += peso_item
                valor_total_estornado += valor_item

            db.session.delete(item)

        db.session.delete(bag)
        db.session.commit()

        if erros_estorno:
            for erro in erros_estorno:
                logger.warning(f'⚠️ Aviso no estorno do bag {bag_codigo}: {erro}')

        logger.info(
            f'✅ Bag #{bag_id} ({bag_codigo}) excluído | '
            f'Itens estornados: {itens_estornados}/{len(itens)} | '
            f'Peso devolvido: {peso_total_estornado:.3f} kg | '
            f'Valor devolvido: R${valor_total_estornado:.2f}'
        )

        return jsonify({
            'sucesso': True,
            'mensagem': 'Bag excluído com sucesso e materiais devolvidos ao estoque original.',
            'resumo_estorno': {
                'itens_estornados': itens_estornados,
                'peso_total_devolvido_kg': round(peso_total_estornado, 4),
                'valor_total_devolvido': round(valor_total_estornado, 2),
                'avisos': erros_estorno
            }
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'❌ Erro ao excluir bag {bag_id}: {str(e)}', exc_info=True)
        return jsonify({'erro': f'Erro interno ao excluir bag: {str(e)}'}), 500


@bp.route('/bags/<int:bag_id>/remover-item/<int:item_id>', methods=['DELETE'])
@jwt_required()
def remover_item_bag(bag_id, item_id):
    """
    Remove um item de um bag e devolve o respectivo peso ao Estoque Ativo.

    Regra de Negócio - Estorno Parcial:
    1. Só permite remover itens de bags com status 'aberto'.
    2. Se o item foi adicionado via Estoque Geral (preço médio), o mapa de consumo
       serializado em observacoes (prefixo ESTOQUE_GERAL:) é lido e cada sublote de
       origem recebe de volta o peso e valor exatos consumidos — FIFO reverso perfeito.
    3. Se o item foi adicionado pela via legada (sublote único), o estorno ocorre
       diretamente ao sublote referenciado em entrada_estoque_id.
    4. Sublotes que estavam 'processado' voltam para 'em_estoque'.
    5. Recalcula peso_acumulado e quantidade_itens do bag após remoção.
    6. Operação atômica: rollback total em qualquer falha.
    """
    try:
        bag = BagProducao.query.get_or_404(bag_id)

        # ---- Validação: só bags abertos permitem remoção de itens ----
        if bag.status != 'aberto':
            return jsonify({
                'erro': 'Só é possível remover itens de bags abertos. '
                        'Reabra o bag antes de remover itens.'
            }), 400

        item = ItemSeparadoProducao.query.filter_by(id=item_id, bag_id=bag_id).first_or_404()

        # Salvar dados do item antes de deletar (para resposta e log)
        nome_item = item.nome_item or 'Material'
        peso_item = float(item.peso_kg or 0)
        valor_item = float(item.valor_estimado or item.custo_proporcional or 0)

        # ======================================================
        # ESTORNO: Prioridade 1 — via mapa de consumo (Estoque Geral / Preço Médio)
        # Prioridade 2 — via sublote único (legado)
        # ======================================================
        estorno_geral = _estornar_item_estoque_geral(item)
        estorno_tipo = 'preco_medio'

        if not estorno_geral:
            estorno_tipo = 'legado'
            # Lógica legada: devolver peso ao sublote único de origem
            if item.entrada_estoque_id:
                sublote = Lote.query.get(item.entrada_estoque_id)
                if sublote:
                    novo_peso = float(sublote.peso_liquido or sublote.peso_total_kg or 0) + peso_item

                    # Reativar sublote se estava zerado/processado
                    if sublote.status == 'processado':
                        sublote.status = 'em_estoque'

                    sublote.peso_liquido = novo_peso
                    sublote.peso_total_kg = novo_peso

                    # Restaurar valor proporcional
                    preco_kg_item = valor_item / peso_item if peso_item > 0 else 0
                    sublote.valor_total = float(sublote.valor_total or 0) + (preco_kg_item * peso_item)
                else:
                    logger.warning(
                        f'⚠️ Sublote ID={item.entrada_estoque_id} não encontrado '
                        f'ao remover item #{item_id} do bag #{bag_id}'
                    )
                    estorno_tipo = 'sem_rastreabilidade'
            else:
                logger.warning(
                    f'⚠️ Item #{item_id} ({nome_item}) sem mapa de consumo e sem '
                    f'entrada_estoque_id — não foi possível estornar ao estoque.'
                )
                estorno_tipo = 'sem_rastreabilidade'

        # ---- Recalcular totais do bag após remoção ----
        bag.peso_acumulado = max(0.0, round(float(bag.peso_acumulado or 0) - peso_item, 4))
        bag.quantidade_itens = max(0, (bag.quantidade_itens or 1) - 1)
        bag.data_atualizacao = now_brasilia()

        # ---- Deletar o item ----
        db.session.delete(item)
        db.session.commit()

        logger.info(
            f'✅ Item #{item_id} ({nome_item}, {peso_item:.3f} kg) removido do bag #{bag_id} | '
            f'Estorno: {estorno_tipo} | Bag restante: {bag.peso_acumulado:.3f} kg'
        )

        return jsonify({
            'sucesso': True,
            'mensagem': f'Material "{nome_item}" ({peso_item:.3f} kg) removido e devolvido ao Estoque Ativo.',
            'estorno_tipo': estorno_tipo,
            'item_removido': {
                'nome': nome_item,
                'peso_kg': peso_item,
                'valor': valor_item
            },
            'bag_info': {
                'id': bag.id,
                'peso_acumulado': float(bag.peso_acumulado),
                'quantidade_itens': bag.quantidade_itens
            }
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'❌ Erro ao remover item {item_id} do bag {bag_id}: {str(e)}', exc_info=True)
        return jsonify({'erro': f'Erro interno ao remover item: {str(e)}'}), 500


@bp.route('/bags/<int:bag_id>/detalhes', methods=['GET'])
@jwt_required()
def detalhes_bag(bag_id):
    """Detalhes completos do bag com cálculo de valor médio"""
    try:
        bag = BagProducao.query.options(
            joinedload(BagProducao.classificacao_grade),
            joinedload(BagProducao.criado_por)
        ).get_or_404(bag_id)
        
        # Buscar todos itens do bag
        itens = ItemSeparadoProducao.query.options(
            joinedload(ItemSeparadoProducao.classificacao_grade)
        ).filter_by(bag_id=bag_id).all()
        
        materiais = []
        total_peso = 0
        total_valor = 0
        
        for item in itens:
            peso = float(item.peso_kg or 0)
            # Usar valor já salvo no item (calculado quando adicionado ao bag)
            valor = float(item.valor_estimado or item.custo_proporcional or 0)
            
            is_estoque_geral = bool(item.observacoes and item.observacoes.startswith('ESTOQUE_GERAL:'))
            fornecedor_nome = 'N/A'
            fornecedor_id_origem = None
            preco_tabela_fornecedor = None
            fornecedores_consumidos = []

            if is_estoque_geral:
                fornecedor_nome = 'Montante dos Fornecedores'
                pm_salvo = 0
                try:
                    meta_eg = json.loads(item.observacoes.replace('ESTOQUE_GERAL:', '', 1))
                    pm_salvo = float(meta_eg.get('pm_kg', 0))
                    fornecedores_consumidos = meta_eg.get('fornecedores_consumidos', [])
                except (ValueError, TypeError, KeyError):
                    pass

                # Se valor é zero ou não foi salvo, usar o Preço Médio do metadado
                if valor <= 0 and pm_salvo > 0 and peso > 0:
                    valor = round(pm_salvo * peso, 2)
                    item.valor_estimado = valor
                    item.custo_proporcional = valor

                preco_kg_efetivo = round(valor / peso, 2) if peso > 0 else (pm_salvo or 0)
                valor_efetivo = valor
            else:
                # Se valor é zero, recalcular dinamicamente a partir do sublote de origem
                if valor <= 0 and peso > 0 and item.entrada_estoque_id:
                    sublote_origem = Lote.query.options(
                        joinedload(Lote.lote_pai)
                    ).get(item.entrada_estoque_id)
                    if sublote_origem:
                        preco_encontrado = _calcular_preco_kg_sublote(sublote_origem)
                        if preco_encontrado > 0:
                            valor = round(preco_encontrado * peso, 2)
                            # Atualizar no banco para não precisar recalcular na próxima vez
                            item.valor_estimado = valor
                            item.custo_proporcional = valor
                
                preco_kg = round(valor / peso, 2) if peso > 0 else 0

                # Buscar fornecedor do lote de origem
                if item.entrada_estoque_id:
                    sublote_origem = Lote.query.options(
                        joinedload(Lote.fornecedor),
                        joinedload(Lote.lote_pai)
                    ).get(item.entrada_estoque_id)
                    if sublote_origem:
                        if sublote_origem.fornecedor:
                            fornecedor_nome = sublote_origem.fornecedor.nome
                            fornecedor_id_origem = sublote_origem.fornecedor_id
                        elif sublote_origem.lote_pai and sublote_origem.lote_pai.fornecedor:
                            fornecedor_nome = sublote_origem.lote_pai.fornecedor.nome
                            fornecedor_id_origem = sublote_origem.lote_pai.fornecedor_id

                # Fallback: observações do item
                if fornecedor_nome == 'N/A' and item.observacoes and item.observacoes.startswith('Fornecedor:'):
                    fornecedor_nome = item.observacoes.replace('Fornecedor: ', '')

                # Buscar preço da tabela atual do fornecedor (apenas informativo, não substitui custo real)
                if fornecedor_id_origem and item.nome_item:
                    material_base = MaterialBase.query.filter(
                        func.lower(MaterialBase.nome) == func.lower(item.nome_item)
                    ).first()
                    if material_base:
                        preco_tabela = FornecedorTabelaPrecos.query.filter_by(
                            fornecedor_id=fornecedor_id_origem,
                            material_id=material_base.id,
                            status='ativo'
                        ).order_by(FornecedorTabelaPrecos.versao.desc()).first()
                        if preco_tabela and preco_tabela.preco_fornecedor:
                            preco_tabela_fornecedor = float(preco_tabela.preco_fornecedor)

                # Usar sempre o custo real de compra (valor_estimado armazenado no momento da compra)
                valor_efetivo = valor
                preco_kg_efetivo = preco_kg

            materiais.append({
                'id': item.id,
                'nome': item.nome_item,
                'peso_kg': round(peso, 3),
                'preco_kg': preco_kg_efetivo,
                'preco_tabela_fornecedor': preco_tabela_fornecedor,
                'valor_total': valor_efetivo,
                'classificacao': item.classificacao_grade.nome if item.classificacao_grade else 'N/A',
                'categoria': item.classificacao_grade.categoria if item.classificacao_grade else 'N/A',
                'fornecedor': fornecedor_nome,
                'is_estoque_geral': is_estoque_geral,
                'fornecedores_consumidos': fornecedores_consumidos,
                'data': item.data_separacao.isoformat() if item.data_separacao else None
            })
            
            total_peso += peso
            total_valor += valor_efetivo
        
        # Salvar atualizações de valor (se algum foi recalculado)
        try:
            db.session.commit()
        except Exception as e:
            logger.warning(f'Erro ao salvar recalculo de valores do bag: {e}')
            db.session.rollback()
        
        media_preco_kg = round(total_valor / total_peso, 2) if total_peso > 0 else 0
        
        bag_dict = bag.to_dict()
        bag_dict['materiais'] = materiais
        bag_dict['total_peso'] = round(total_peso, 3)
        bag_dict['total_valor'] = round(total_valor, 2)
        bag_dict['media_preco_kg'] = media_preco_kg
        bag_dict['total_materiais'] = len(materiais)
        
        return jsonify(bag_dict)
    except Exception as e:
        logger.error(f'Erro ao obter detalhes do bag {bag_id}: {str(e)}')
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


# ============================
# APAGAR LOTE COMPLETO (lote + sublotes)
# ============================

@bp.route('/lotes/<int:lote_id>', methods=['DELETE'])
@jwt_required()
def apagar_lote_completo(lote_id):
    """Apaga completamente um lote e todos os seus sublotes do sistema."""
    try:
        current_user_id = get_jwt_identity()
        usuario = Usuario.query.get(current_user_id)

        # Apenas admin pode apagar lotes
        is_admin = usuario and usuario.tipo in ['admin', 'gestor']
        if not is_admin:
            return jsonify({'erro': 'Apenas administradores podem apagar lotes'}), 403

        lote = Lote.query.get(lote_id)
        if not lote:
            return jsonify({'erro': 'Lote não encontrado'}), 404

        numero_lote = lote.numero_lote

        # Coletar todos os sublotes deste lote
        sublotes = Lote.query.filter_by(lote_pai_id=lote_id).all()
        sublote_ids = [s.id for s in sublotes]

        logger.info(f'🗑️ Apagando lote {numero_lote} (id={lote_id}) com {len(sublote_ids)} sublotes. Usuário: {current_user_id}')

        # Para cada sublote e para o lote principal, apagar itens separados e atualizar Bags
        all_ids = [lote_id] + sublote_ids
        
        itens_para_apagar = ItemSeparadoProducao.query.filter(
            ItemSeparadoProducao.entrada_estoque_id.in_(all_ids)
        ).all()
        
        bags_afetados = set()
        for item in itens_para_apagar:
            if item.bag_id:
                bag = BagProducao.query.get(item.bag_id)
                if bag:
                    bag.peso_acumulado = max(0, float(bag.peso_acumulado or 0) - float(item.peso_kg or 0))
                    bag.quantidade_itens = max(0, (bag.quantidade_itens or 0) - (item.quantidade or 1))
                    bags_afetados.add(bag.id)
            
            db.session.delete(item)
        
        db.session.flush()


        # Desassociar itens de solicitação (não apagar, apenas remover referência)
        from app.models import ItemSolicitacao
        ItemSolicitacao.query.filter_by(lote_id=lote_id).update({'lote_id': None})
        for sid in sublote_ids:
            ItemSolicitacao.query.filter_by(lote_id=sid).update({'lote_id': None})
        db.session.flush()

        # Apagar sublotes (o cascade cuida de movimentações, separação, entrada_estoque, etc.)
        for sublote in sublotes:
            db.session.delete(sublote)
        db.session.flush()

        # Apagar o lote principal
        db.session.delete(lote)
        db.session.commit()

        logger.info(f'✅ Lote {numero_lote} e {len(sublote_ids)} sublote(s) apagados com sucesso.')
        return jsonify({
            'sucesso': True,
            'mensagem': f'Lote {numero_lote} e {len(sublote_ids)} sublote(s) apagados com sucesso.'
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'❌ Erro ao apagar lote {lote_id}: {str(e)}')
        import traceback
        traceback.print_exc()
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


# ============================
# ESTOQUE GERAL - Visão Consolidada com Preço Médio
# Regra de Negócio: Agrupa todos os sublotes ativos por nome de material,
# eliminando a divisão por fornecedor. Calcula o Preço Médio Ponderado:
#   PM = Σ(Valor_i) / Σ(Peso_i)
# onde i são os sublotes que compõem o saldo do material.
# ============================

def _extrair_nome_material(sublote):
    """Extrai o nome do material de um sublote a partir das observações ou tipo_lote.
    Prioridade: MATERIAL:/MATERIAL_MANUAL: nas observações > tipo_lote.nome > 'Material'
    """
    nome = 'Material'
    if sublote.observacoes:
        for parte in sublote.observacoes.split('|'):
            p = parte.strip()
            if p.startswith('MATERIAL:') or p.startswith('MATERIAL_MANUAL:'):
                nome = p.replace('MATERIAL_MANUAL:', '').replace('MATERIAL:', '').strip()
                break
    if nome == 'Material' and sublote.tipo_lote:
        nome = sublote.tipo_lote.nome
    return nome


def _buscar_sublotes_material(material_nome, categoria=''):
    """
    Busca todos os sublotes ativos de um material específico, ordenados por FIFO (data_criacao ASC).
    Usado para o consumo sequencial na baixa por preço médio.
    
    Parâmetros:
        material_nome: Nome do material para filtrar
        categoria: Categoria/classificação opcional para refinar a busca
    
    Retorna:
        Lista de objetos Lote (sublotes) ordenados por data de criação (FIFO)
    """
    status_ativos = ['em_estoque', 'disponivel', 'aprovado', 'CRIADO_SEPARACAO', 'criado_separacao']

    sublotes_query = Lote.query.options(
        joinedload(Lote.tipo_lote),
        joinedload(Lote.fornecedor),
        joinedload(Lote.lote_pai)
    ).filter(
        Lote.status.in_(status_ativos),
        Lote.bloqueado == False,
        db.or_(
            Lote.peso_liquido > 0.001,
            Lote.peso_total_kg > 0.001
        )
    ).order_by(Lote.data_criacao.asc()).all()

    resultado = []
    for sublote in sublotes_query:
        nome = _extrair_nome_material(sublote)
        if nome.lower().strip() == material_nome.lower().strip():
            # Se categoria foi especificada, filtrar também
            if categoria:
                cat_sublote = sublote.classificacao_predominante or ''
                if not cat_sublote and sublote.observacoes:
                    for parte in sublote.observacoes.split('|'):
                        if parte.strip().startswith('CLASSIFICACAO:'):
                            cat_sublote = parte.replace('CLASSIFICACAO:', '').strip()
                            break
                if cat_sublote.lower() != categoria.lower():
                    continue
            resultado.append(sublote)

    return resultado


def _estornar_item_estoque_geral(item):
    """
    Estorna um item que foi adicionado via Estoque Geral (Preço Médio).

    Regra de Negócio - Estorno/Rollback:
    Lê o mapa de consumo do item (armazenado em observacoes com prefixo ESTOQUE_GERAL:)
    e restaura o peso e valor exatos em cada sublote de origem.
    Isso garante reversão perfeita sem perda de centavos ou distorção de preço médio.

    Formato do mapa: ESTOQUE_GERAL:{"tipo":"preco_medio","pm_kg":X,"consumo":[{"sid":ID,"peso":P,"valor":V},...]}

    Retorna True se o estorno foi realizado com sucesso, False se não é item de estoque geral.
    """
    if not item.observacoes or not item.observacoes.startswith('ESTOQUE_GERAL:'):
        return False  # Não é um item de estoque geral — usar lógica legada

    try:
        json_str = item.observacoes.replace('ESTOQUE_GERAL:', '', 1)
        dados = json.loads(json_str)
        consumo = dados.get('consumo', [])

        for entry in consumo:
            sublote_id = entry.get('sid')
            peso_consumido = float(entry.get('peso', 0))
            valor_consumido = float(entry.get('valor', 0))

            if not sublote_id or peso_consumido <= 0:
                continue

            sublote = Lote.query.get(sublote_id)
            if not sublote:
                logger.warning(f'⚠️ Estorno: sublote {sublote_id} não encontrado — ignorando')
                continue

            # Restaurar peso ao sublote de origem
            peso_atual = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
            novo_peso = peso_atual + peso_consumido
            sublote.peso_liquido = novo_peso
            sublote.peso_total_kg = novo_peso

            # Restaurar valor proporcional
            sublote.valor_total = float(sublote.valor_total or 0) + valor_consumido

            # Reativar sublote se estava processado (zerado)
            if sublote.status == 'processado':
                sublote.status = 'em_estoque'

            # Restaurar peso no lote pai
            if sublote.lote_pai_id:
                pai = Lote.query.get(sublote.lote_pai_id)
                if pai:
                    novo_pai_peso = float(pai.peso_liquido or pai.peso_total_kg or 0) + peso_consumido
                    pai.peso_liquido = round(novo_pai_peso, 4)
                    pai.peso_total_kg = round(novo_pai_peso, 4)

            logger.info(f'✅ Estorno: sublote {sublote_id} restaurado +{peso_consumido:.3f}kg, +R${valor_consumido:.2f}')

        return True

    except (json.JSONDecodeError, KeyError, ValueError) as e:
        logger.error(f'❌ Erro ao parsear mapa de consumo para estorno: {str(e)}')
        return False


@bp.route('/geral', methods=['GET'])
@jwt_required()
def listar_estoque_geral():
    """
    Visão consolidada do Estoque Ativo agrupada por material/classificação.
    Elimina a obrigatoriedade de seleção por fornecedor na montagem de lotes.

    Fórmula do Preço Médio Ponderado para cada material j:
        PM(j) = Σ(Peso_i × CustoUnit_i) / Σ(Peso_i)
        onde i são os sublotes ativos que compõem o saldo do material j.

    Retorna lista de materiais com:
    - material_nome, categoria, peso_disponivel, valor_total, preco_medio_kg
    - qtd_sublotes, fornecedores (lista), sublotes_ids, sublotes_detalhe (admin only)
    """
    try:
        # Verificar permissão do usuário para visualização de preços
        current_user_id = get_jwt_identity()
        usuario = Usuario.query.get(current_user_id)
        is_admin_or_gestor = False
        if usuario:
            is_tipo_ok = usuario.tipo in ['admin', 'gestor']
            is_perfil_ok = usuario.perfil and 'gestor' in usuario.perfil.nome.lower()
            is_admin_or_gestor = is_tipo_ok or is_perfil_ok

        # Buscar todos os sublotes ativos com peso > 0
        sublotes_ativos = Lote.query.options(
            joinedload(Lote.tipo_lote),
            joinedload(Lote.fornecedor),
            joinedload(Lote.lote_pai)
        ).filter(
            Lote.status.in_(['em_estoque', 'disponivel', 'aprovado', 'CRIADO_SEPARACAO', 'criado_separacao']),
            Lote.bloqueado == False,
            db.or_(
                Lote.peso_liquido > 0.001,
                Lote.peso_total_kg > 0.001
            )
        ).order_by(Lote.data_criacao.asc()).all()

        # ----------------------------------------------------------------
        # Preço médio por material: mesma fórmula e fonte do Total Compra.
        # Σ(preco_por_kg_snapshot × peso_kg) / Σ(peso_kg) por MaterialBase.
        # Uma única query — sem N+1. Lookup pelo nome normalizado (upper).
        # ----------------------------------------------------------------
        oc_status_ok = [
            'aprovada', 'aprovada_adm', 'em_transporte', 'recebida',
            'conferida', 'conferido', 'em_conferencia', 'finalizada',
            'concluido', 'concluida'
        ]
        rows_preco = db.session.query(
            MaterialBase.nome,
            func.sum(ItemSolicitacao.preco_por_kg_snapshot * ItemSolicitacao.peso_kg).label('vpeso'),
            func.sum(ItemSolicitacao.peso_kg).label('peso')
        ).join(
            ItemSolicitacao.material
        ).join(
            ItemSolicitacao.solicitacao
        ).join(
            Solicitacao.ordem_compra
        ).filter(
            OrdemCompra.status.in_(oc_status_ok),
            ItemSolicitacao.preco_por_kg_snapshot > 0,
            ItemSolicitacao.peso_kg > 0
        ).group_by(
            MaterialBase.nome
        ).all()

        # {NOME_UPPER: preco_medio_ponderado}
        preco_por_material = {}
        for row in rows_preco:
            p = float(row.peso or 0)
            if p > 0:
                preco_por_material[row.nome.upper()] = float(row.vpeso) / p

        # Agrupar por (material_nome, categoria)
        materiais_agrupados = {}

        for sublote in sublotes_ativos:
            nome_material = _extrair_nome_material(sublote)

            # Extrair categoria/classificação
            categoria = sublote.classificacao_predominante or ''
            if not categoria and sublote.observacoes:
                for parte in sublote.observacoes.split('|'):
                    if parte.strip().startswith('CLASSIFICACAO:'):
                        categoria = parte.replace('CLASSIFICACAO:', '').strip()
                        break

            peso = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
            if peso <= 0.001:
                continue

            # Preço/kg: mesmo critério do Total Compra (lookup por nome do material)
            # Fallback para cadeia de prioridades se o material não tiver OC aprovada
            preco_kg = preco_por_material.get(nome_material.upper(), 0.0)
            if preco_kg <= 0:
                preco_kg = _calcular_preco_kg_sublote(sublote)
            valor = preco_kg * peso

            # Chave de agrupamento: material + categoria
            chave = f"{nome_material}||{categoria}"

            if chave not in materiais_agrupados:
                materiais_agrupados[chave] = {
                    'material_nome': nome_material,
                    'categoria': categoria,
                    'peso_disponivel': 0.0,
                    'valor_total': 0.0,
                    'sublotes': [],
                    'fornecedores': set()
                }

            grupo = materiais_agrupados[chave]
            grupo['peso_disponivel'] += peso
            grupo['valor_total'] += valor
            grupo['sublotes'].append({
                'id': sublote.id,
                'numero_lote': sublote.numero_lote,
                'peso': round(peso, 3),
                'preco_kg': round(preco_kg, 2),
                'valor': round(valor, 2),
                'fornecedor': sublote.fornecedor.nome if sublote.fornecedor else 'N/A',
                'data_criacao': sublote.data_criacao.isoformat() if sublote.data_criacao else None
            })
            if sublote.fornecedor:
                grupo['fornecedores'].add(sublote.fornecedor.nome)

        # Formatar resultado final
        resultado = []
        for chave, grupo in materiais_agrupados.items():
            peso_total = grupo['peso_disponivel']
            valor_total = grupo['valor_total']

            # ============================================================
            # CÁLCULO DO PREÇO MÉDIO PONDERADO (peso = volume)
            # PM = Σ(Valor_i) / Σ(Peso_i) = Valor_Total / Peso_Total
            # ============================================================
            preco_medio = round(valor_total / peso_total, 2) if peso_total > 0 else 0.0

            item = {
                'material_nome': grupo['material_nome'],
                'categoria': grupo['categoria'],
                'peso_disponivel': round(peso_total, 3),
                'valor_total': round(valor_total, 2) if is_admin_or_gestor else 0,
                'preco_medio_kg': preco_medio if is_admin_or_gestor else 0,
                'show_prices': is_admin_or_gestor,
                'qtd_sublotes': len(grupo['sublotes']),
                'fornecedores': sorted(list(grupo['fornecedores'])),
                'sublotes_ids': [s['id'] for s in grupo['sublotes']],
                'sublotes_detalhe': grupo['sublotes'] if is_admin_or_gestor else []
            }
            resultado.append(item)

        # Ordenar por peso disponível decrescente
        resultado.sort(key=lambda x: -x['peso_disponivel'])

        logger.info(f'📦 Estoque Geral: {len(resultado)} materiais consolidados')
        return jsonify(resultado)

    except Exception as e:
        logger.error(f'❌ Erro ao listar estoque geral consolidado: {str(e)}')
        import traceback
        traceback.print_exc()
        logger.error(f'Erro interno: {e}', exc_info=True)
        return jsonify({'erro': 'Erro interno no servidor'}), 500


@bp.route('/orphan-lotes', methods=['GET'])
@jwt_required()
def listar_lotes_orfaos():
    """
    GET /api/estoque-ativo/orphan-lotes?dry_run=true&apply=false

    Lista todos os lotes/sublotes ativos cujo vínculo com a compra original foi perdido:
      - solicitacao_origem_id aponta para uma Solicitação inexistente (ou é NULL e oc_id
        aponta para uma OC inexistente)
      - lote_pai_id aponta para um lote que não existe mais (sublote órfão de pai deletado)

    Usado para auditoria e para a correção dos dados já afetados.
    Nunca altera dados (dry_run sempre respeitado na listagem).
    """
    usuario_id = get_jwt_identity()
    usuario = Usuario.query.get(usuario_id)
    if not usuario or usuario.tipo not in ('admin', 'gestor'):
        return jsonify({'erro': 'Acesso negado — requer admin ou gestor'}), 403

    try:
        STATUSES_ATIVOS = [
            'em_estoque', 'disponivel', 'aprovado',
            'CRIADO_SEPARACAO', 'criado_separacao',
            'PROCESSADO', 'processado',
            'AGUARDANDO_SEPARACAO', 'EM_SEPARACAO'
        ]

        # 1. Sublotes cujo lote pai foi deletado
        sublotes_pai_deletado = Lote.query.filter(
            Lote.status.in_(STATUSES_ATIVOS),
            Lote.lote_pai_id.isnot(None),
            Lote.bloqueado == False,
            ~Lote.query.session.query(Lote.id).filter(
                Lote.id == db.literal_column('lotes.lote_pai_id')
            ).exists()
        ).all()

        # 2. Lotes pai cujo solicitacao_origem_id aponta para Solicitação inexistente
        lotes_sol_deletada = Lote.query.filter(
            Lote.status.in_(STATUSES_ATIVOS),
            Lote.lote_pai_id.is_(None),
            Lote.solicitacao_origem_id.isnot(None),
            Lote.bloqueado == False,
            ~db.session.query(Solicitacao.id).filter(
                Solicitacao.id == Lote.solicitacao_origem_id
            ).exists()
        ).all()

        # 3. Lotes pai sem solicitacao_origem_id mas com oc_id que não existe mais
        lotes_oc_deletada = Lote.query.filter(
            Lote.status.in_(STATUSES_ATIVOS),
            Lote.lote_pai_id.is_(None),
            Lote.solicitacao_origem_id.is_(None),
            Lote.oc_id.isnot(None),
            Lote.bloqueado == False,
            ~db.session.query(OrdemCompra.id).filter(
                OrdemCompra.id == Lote.oc_id
            ).exists()
        ).all()

        def _serializar(lote, motivo):
            nome_material = _extrair_nome_material(lote)
            peso = float(lote.peso_liquido or lote.peso_total_kg or 0)
            return {
                'numero_lote': lote.numero_lote,
                'motivo': motivo,
                'fornecedor': lote.fornecedor.nome if lote.fornecedor else 'N/A',
                'material': nome_material,
                'peso_kg': round(peso, 3),
                'status': lote.status,
                'lote_pai_id': lote.lote_pai_id,
                'solicitacao_origem_id': lote.solicitacao_origem_id,
                'oc_id': lote.oc_id,
                'data_criacao': lote.data_criacao.isoformat() if lote.data_criacao else None,
            }

        orfaos = (
            [_serializar(l, 'pai_deletado') for l in sublotes_pai_deletado] +
            [_serializar(l, 'solicitacao_deletada') for l in lotes_sol_deletada] +
            [_serializar(l, 'oc_deletada') for l in lotes_oc_deletada]
        )

        peso_total_orfao = sum(o['peso_kg'] for o in orfaos)

        return jsonify({
            'dry_run': True,
            'total_orfaos': len(orfaos),
            'peso_total_kg': round(peso_total_orfao, 3),
            'orfaos': orfaos
        })

    except Exception as e:
        logger.error(f'❌ Erro ao listar lotes órfãos: {e}', exc_info=True)
        return jsonify({'erro': str(e)}), 500


@bp.route('/bags/adicionar-materiais-geral', methods=['POST'])
@jwt_required()
def adicionar_materiais_bag_estoque_geral():
    """
    Adiciona materiais ao bag a partir da visão consolidada do Estoque Geral.

    ==========================================
    REGRAS DE NEGÓCIO - DEDUÇÃO POR PREÇO MÉDIO
    ==========================================
    1. Pré-validação de TODOS os materiais antes de qualquer modificação no banco.
       Se qualquer material tiver saldo insuficiente ou não for encontrado, a requisição
       inteira é rejeitada com mensagem clara — sem efeitos colaterais parciais.
    2. Calcula o Preço Médio Ponderado do material:
       PM = Σ(Valor_i) / Σ(Peso_i), onde i = sublotes ativos do material
    3. O valor do item no bag é: Valor = Peso_retirar × PM
    4. A baixa nos sublotes é feita por FIFO (First In First Out - data_criacao ASC)
    5. Um mapa de consumo é serializado no campo observacoes do item:
       ESTOQUE_GERAL:{"tipo":"preco_medio","pm_kg":PM,"consumo":[{sid,peso,valor,preco_kg_original},...]}

    ==========================================
    REGRAS DE NEGÓCIO - ESTORNO / ROLLBACK
    ==========================================
    Ao excluir o item do bag, a função _estornar_item_estoque_geral() lê o mapa
    de consumo e restaura o peso e valor exatos em cada sublote de origem.
    Isso garante reversão matematicamente perfeita.

    Payload esperado:
    {
        "bag_id": 123,
        "materiais": [
            {"material_nome": "Placa High Grade", "categoria": "HIGH_GRADE", "peso_enviar": 0.11}
        ]
    }
    """
    try:
        data = request.get_json()
        if not data:
            return jsonify({'erro': 'Payload JSON inválido ou ausente'}), 400

        bag_id = data.get('bag_id')
        materiais = data.get('materiais', [])

        if not bag_id:
            return jsonify({'erro': 'Bag não selecionado'}), 400
        if not materiais:
            return jsonify({'erro': 'Nenhum material selecionado'}), 400

        bag = BagProducao.query.filter_by(id=bag_id).with_for_update().first_or_404()
        if bag.status != 'aberto':
            return jsonify({'erro': 'Este bag está fechado e não aceita mais materiais. Reabra-o para continuar.'}), 400

        current_user_id = get_jwt_identity()

        # ============================================================
        # PRÉ-VALIDAÇÃO: Verificar todos os materiais ANTES de qualquer
        # modificação no banco (falha rápida, sem efeitos colaterais)
        # ============================================================
        erros_validacao = []
        contextos_validados = []  # Lista de dicts com dados calculados para a fase de execução

        materiais_limpos = [m for m in materiais if m.get('material_nome', '').strip() and float(m.get('peso_enviar', 0)) > 0]
        if not materiais_limpos:
            return jsonify({'erro': 'Todos os materiais têm nome ou peso inválido.'}), 400

        for mat in materiais_limpos:
            material_nome = mat.get('material_nome', '').strip()
            categoria = mat.get('categoria', '')
            peso_enviar = float(mat.get('peso_enviar', 0))

            # Buscar sublotes ativos do material (FIFO)
            sublotes = _buscar_sublotes_material(material_nome, categoria)

            if not sublotes:
                erros_validacao.append(
                    f'Material "{material_nome}" (categoria: {categoria or "N/A"}) não encontrado no Estoque Ativo. '
                    f'Verifique se há sublotes disponíveis.'
                )
                continue

            # Calcular saldo total e Preço Médio Ponderado
            peso_total_estoque = sum(float(s.peso_liquido or s.peso_total_kg or 0) for s in sublotes)
            valor_total_estoque = sum(
                _calcular_preco_kg_sublote(s) * float(s.peso_liquido or s.peso_total_kg or 0)
                for s in sublotes
            )

            if peso_total_estoque <= 0.001:
                erros_validacao.append(
                    f'Material "{material_nome}" está sem saldo disponível no Estoque Ativo.'
                )
                continue

            # Validação estrita de saldo — erro explícito, sem ignorar silenciosamente
            if peso_enviar > peso_total_estoque + 0.005:  # tolerância de 5g para arredondamentos
                erros_validacao.append(
                    f'Saldo insuficiente para "{material_nome}": '
                    f'disponível {peso_total_estoque:.3f} kg, solicitado {peso_enviar:.3f} kg. '
                    f'Reduza a quantidade ou selecione menos material.'
                )
                continue

            # Usar PM das OCs aprovadas (mesmo critério do Estoque Geral) para garantir
            # que o valor gravado no bag bata com o exibido na tela.
            # Fallback para cálculo por sublote apenas se não houver snapshot de OC.
            pm_oc = _get_preco_medio_oc(material_nome)
            preco_medio = pm_oc if pm_oc > 0 else (valor_total_estoque / peso_total_estoque)

            contextos_validados.append({
                'material_nome': material_nome,
                'categoria': categoria,
                'peso_enviar': peso_enviar,
                'sublotes': sublotes,
                'preco_medio': preco_medio,
                'peso_total_estoque': peso_total_estoque,
            })

        # Se qualquer material falhou na validação, rejeitar TUDO sem tocar no banco
        if erros_validacao:
            return jsonify({
                'erro': 'Não foi possível processar a requisição devido a problemas nos materiais selecionados.',
                'detalhes': erros_validacao
            }), 400

        # ============================================================
        # EXECUÇÃO: Todos validados — agora processar as deduções FIFO
        # ============================================================
        total_peso_adicionado = 0
        total_itens_adicionados = 0
        itens_adicionados_resumo = []

        for ctx in contextos_validados:
            material_nome = ctx['material_nome']
            categoria = ctx['categoria']
            peso_enviar = ctx['peso_enviar']
            sublotes = ctx['sublotes']
            preco_medio = ctx['preco_medio']

            # ---- PASSO 3: Consumir sublotes em ordem FIFO ----
            peso_restante = peso_enviar
            mapa_consumo = []

            for sublote in sublotes:
                if peso_restante <= 0.001:
                    break

                peso_sublote = float(sublote.peso_liquido or sublote.peso_total_kg or 0)
                if peso_sublote <= 0.001:
                    continue

                peso_consumir = min(peso_restante, peso_sublote)
                preco_kg_sublote = _calcular_preco_kg_sublote(sublote)
                valor_consumido = preco_kg_sublote * peso_consumir

                mapa_consumo.append({
                    'sid': sublote.id,
                    'peso': round(peso_consumir, 4),
                    'valor': round(valor_consumido, 2),
                    'preco_kg_original': round(preco_kg_sublote, 4)
                })

                # Deduzir saldo do sublote
                novo_peso = peso_sublote - peso_consumir
                if novo_peso < 0.01:
                    sublote.status = 'processado'
                    sublote.peso_liquido = 0
                    sublote.peso_total_kg = 0
                    sublote.valor_total = 0
                else:
                    sublote.peso_liquido = round(novo_peso, 4)
                    sublote.peso_total_kg = round(novo_peso, 4)
                    valor_total_original = float(sublote.valor_total or 0)
                    if valor_total_original > 0 and peso_sublote > 0:
                        sublote.valor_total = round((novo_peso / peso_sublote) * valor_total_original, 2)

                # Propagar dedução ao lote pai para manter peso_materia_prima correto
                if sublote.lote_pai_id and sublote.lote_pai:
                    pai = sublote.lote_pai
                    novo_pai_peso = max(0.0, float(pai.peso_liquido or pai.peso_total_kg or 0) - peso_consumir)
                    pai.peso_liquido = round(novo_pai_peso, 4)
                    pai.peso_total_kg = round(novo_pai_peso, 4)

                peso_restante -= peso_consumir

            # ---- PASSO 4: Determinar classificação para o item do bag ----
            item_classificacao_id = bag.classificacao_grade_id  # fallback
            # Prioridade: buscar pelo nome do material (mais preciso)
            classif_por_nome = ClassificacaoGrade.query.filter(
                func.lower(ClassificacaoGrade.nome) == func.lower(material_nome),
                ClassificacaoGrade.ativo == True
            ).first()
            if classif_por_nome:
                item_classificacao_id = classif_por_nome.id
            elif categoria:
                classif_match = ClassificacaoGrade.query.filter(
                    func.lower(ClassificacaoGrade.categoria) == categoria.lower(),
                    ClassificacaoGrade.ativo == True
                ).first()
                if classif_match:
                    item_classificacao_id = classif_match.id

            # ---- PASSO 5: Calcular valor usando Preço Médio ----
            valor_item_bag = round(preco_medio * peso_enviar, 2)

            # ---- PASSO 6: Coletar fornecedores consumidos para rastreabilidade ----
            sids_consumidos = {entry['sid'] for entry in mapa_consumo}
            fornecedores_consumidos = []
            for s in sublotes:
                if s.id in sids_consumidos:
                    fnome = (
                        s.fornecedor.nome if s.fornecedor
                        else (s.lote_pai.fornecedor.nome if s.lote_pai and s.lote_pai.fornecedor else None)
                    )
                    if fnome and fnome not in fornecedores_consumidos:
                        fornecedores_consumidos.append(fnome)

            # ---- PASSO 7: Serializar mapa de consumo para estorno futuro ----
            consumo_json = json.dumps({
                'tipo': 'preco_medio',
                'origem': 'ESTOQUE_GERAL',
                'fornecedor_origem': 'Montante dos Fornecedores',
                'fornecedores_consumidos': fornecedores_consumidos,
                'pm_kg': round(preco_medio, 4),
                'consumo': mapa_consumo
            }, ensure_ascii=False)

            # ---- PASSO 8: Criar item no bag ----
            novo_item = ItemSeparadoProducao(
                classificacao_grade_id=item_classificacao_id,
                nome_item=material_nome,
                peso_kg=peso_enviar,
                quantidade=1,
                valor_estimado=valor_item_bag,
                custo_proporcional=valor_item_bag,
                separado_por_id=current_user_id,
                data_separacao=now_brasilia(),
                bag_id=bag_id,
                entrada_estoque_id=mapa_consumo[0]['sid'] if mapa_consumo else None,
                observacoes=f"ESTOQUE_GERAL:{consumo_json}"
            )
            db.session.add(novo_item)

            total_peso_adicionado += peso_enviar
            total_itens_adicionados += 1
            itens_adicionados_resumo.append({
                'material': material_nome,
                'peso_kg': round(peso_enviar, 4),
                'preco_medio_kg': round(preco_medio, 4),
                'valor_total': valor_item_bag,
                'sublotes_consumidos': len(mapa_consumo)
            })

            logger.info(
                f'✅ Material "{material_nome}" ({peso_enviar:.3f}kg) adicionado ao bag #{bag_id} '
                f'a PM=R${preco_medio:.4f}/kg | Sublotes consumidos: {len(mapa_consumo)}'
            )

        # ---- PASSO 9: Atualizar totais do bag ----
        bag.peso_acumulado = round(float(bag.peso_acumulado or 0) + total_peso_adicionado, 4)
        bag.quantidade_itens = (bag.quantidade_itens or 0) + total_itens_adicionados
        bag.data_atualizacao = now_brasilia()

        db.session.commit()

        return jsonify({
            'sucesso': True,
            'mensagem': f'{total_itens_adicionados} material(is) adicionado(s) ao bag via Preço Médio.',
            'peso_adicionado': round(total_peso_adicionado, 3),
            'itens_adicionados': itens_adicionados_resumo,
            'bag': bag.to_dict()
        })

    except Exception as e:
        db.session.rollback()
        logger.error(f'❌ Erro ao adicionar materiais (estoque geral) ao bag: {str(e)}', exc_info=True)
        return jsonify({'erro': f'Erro interno ao adicionar materiais: {str(e)}'}), 500

