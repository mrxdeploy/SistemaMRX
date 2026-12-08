from flask import Blueprint, request, jsonify, send_file
from flask_jwt_extended import jwt_required, get_jwt_identity
from app.models import db, MaterialBase, TabelaPreco, TabelaPrecoItem, Usuario
from app.auth import admin_required
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from io import BytesIO
from datetime import datetime
from app.utils.datetime_br import now_brasilia
import logging # Import the logging module

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def garantir_tabelas_preco():
    """Garante que as 3 tabelas de preço necessárias existam no banco de dados"""
    tabelas_existentes = TabelaPreco.query.all()

    if len(tabelas_existentes) >= 3:
        return tabelas_existentes

    # Criar as tabelas faltantes
    niveis_necessarios = {1, 2, 3}
    niveis_existentes = {t.nivel_estrelas for t in tabelas_existentes}
    niveis_faltantes = niveis_necessarios - niveis_existentes

    for nivel in niveis_faltantes:
        nome_estrelas = "Estrela" if nivel == 1 else "Estrelas"
        tabela = TabelaPreco(
            nome=f'{nivel} {nome_estrelas}',
            nivel_estrelas=nivel,
            ativo=True
        )
        db.session.add(tabela)

    db.session.flush()
    return TabelaPreco.query.all()

bp = Blueprint('materiais_base', __name__, url_prefix='/api/materiais-base')

def gerar_codigo_automatico():
    ultimo_material = MaterialBase.query.order_by(MaterialBase.id.desc()).first()
    if ultimo_material and ultimo_material.codigo:
        try:
            numero = int(ultimo_material.codigo.replace('MAT', ''))
            return f'MAT{numero + 1:03d}'
        except (ValueError, TypeError, KeyError):
            pass

    proximo_id = MaterialBase.query.count() + 1
    return f'MAT{proximo_id:03d}'

@bp.route('', methods=['GET'])
@jwt_required()
def listar_materiais():
    """Lista todos os materiais base ativos - SEM informações de preços para compradores"""
    try:
        usuario_id = get_jwt_identity()
        usuario = Usuario.query.get(usuario_id)

        materiais = MaterialBase.query.filter_by(ativo=True).order_by(MaterialBase.nome).all()

        # Se não for admin, remover informações de preços/estrelas
        if usuario and usuario.tipo != 'admin':
            return jsonify([{
                'id': m.id,
                'codigo': m.codigo,
                'nome': m.nome,
                'classificacao': m.classificacao,
                'descricao': m.descricao,
                'ativo': m.ativo,
                'data_cadastro': m.data_cadastro.isoformat() if m.data_cadastro else None,
                'data_atualizacao': m.data_atualizacao.isoformat() if m.data_atualizacao else None
            } for m in materiais]), 200

        # Admin vê tudo
        return jsonify([m.to_dict() for m in materiais]), 200
    except Exception as e:
        logger.error(f'Erro ao listar materiais: {str(e)}')
        return jsonify({'erro': f'Erro ao listar materiais: {str(e)}'}), 500

@bp.route('/<int:id>', methods=['GET'])
@jwt_required()
def obter_material(id):
    try:
        material = MaterialBase.query.get(id)

        if not material:
            return jsonify({'erro': 'Material não encontrado'}), 404

        return jsonify(material.to_dict()), 200

    except Exception as e:
        logger.error(f'Erro ao obter material: {str(e)}')
        return jsonify({'erro': f'Erro ao obter material: {str(e)}'}), 500

@bp.route('', methods=['POST'])
@admin_required
def criar_material():
    try:
        data = request.get_json()

        required_fields = ['nome', 'classificacao']
        for field in required_fields:
            if field not in data:
                return jsonify({'erro': f'Campo {field} é obrigatório'}), 400

        if data['classificacao'] not in ['high', 'mg1', 'mg2', 'low']:
            return jsonify({'erro': 'Classificação deve ser: high, mg1, mg2 ou low'}), 400

        material_existente = MaterialBase.query.filter_by(nome=data['nome']).first()
        if material_existente:
            return jsonify({'erro': 'Já existe um material com este nome'}), 400

        codigo = data.get('codigo') or gerar_codigo_automatico()
        codigo_existente = MaterialBase.query.filter_by(codigo=codigo).first()
        if codigo_existente:
            return jsonify({'erro': 'Código já está em uso'}), 400

        total_materiais = MaterialBase.query.count()
        if total_materiais >= 500:
            return jsonify({'erro': 'Limite de 500 materiais atingido'}), 400

        material = MaterialBase(
            codigo=codigo,
            nome=data['nome'],
            classificacao=data['classificacao'],
            descricao=data.get('descricao', ''),
            ativo=True
        )
        db.session.add(material)
        db.session.flush()

        tabelas_preco = garantir_tabelas_preco()
        precos = data.get('precos', {})

        if not precos:
            # Ao criar material, o fornecedor deve adicionar os materiais e valores corretamente
            # Portanto, não é mais obrigatório fornecer os preços no cadastro inicial.
            # O fornecedor adicionará os preços posteriormente na tabela de preços do fornecedor.
            pass
        else:
            # Validar que TODOS os 3 preços estão presentes e são válidos
            precos_validados = {}
            for tabela in tabelas_preco:
                preco_key = f'preco_{tabela.nivel_estrelas}_estrela'
                preco_valor_raw = precos.get(preco_key)

                # Rejeitar se o preço não foi fornecido
                if preco_valor_raw is None or preco_valor_raw == '':
                    return jsonify({'erro': f'Preço para {tabela.nivel_estrelas} estrela(s) é obrigatório'}), 400

                # Tentar converter para float
                try:
                    preco_valor = float(preco_valor_raw)
                except (ValueError, TypeError):
                    return jsonify({'erro': f'Preço para {tabela.nivel_estrelas} estrela(s) deve ser um número válido'}), 400

                # Validar que o preço é positivo
                if preco_valor <= 0:
                    return jsonify({'erro': f'Preço para {tabela.nivel_estrelas} estrela(s) deve ser maior que zero'}), 400

                precos_validados[tabela.id] = preco_valor

            # Agora criar os itens de preço com valores validados
            for tabela in tabelas_preco:
                preco_item = TabelaPrecoItem(
                    tabela_preco_id=tabela.id,
                    material_id=material.id,
                    preco_por_kg=precos_validados[tabela.id],
                    ativo=True
                )
                db.session.add(preco_item)

        db.session.commit()

        return jsonify({
            'mensagem': 'Material criado com sucesso',
            'material': material.to_dict()
        }), 201

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao criar material: {str(e)}')
        return jsonify({'erro': f'Erro ao criar material: {str(e)}'}), 500

@bp.route('/<int:id>', methods=['PUT'])
@admin_required
def atualizar_material(id):
    try:
        material = MaterialBase.query.get(id)

        if not material:
            return jsonify({'erro': 'Material não encontrado'}), 404

        data = request.get_json()

        if 'nome' in data and data['nome'] != material.nome:
            material_existente = MaterialBase.query.filter_by(nome=data['nome']).first()
            if material_existente:
                return jsonify({'erro': 'Já existe um material com este nome'}), 400
            material.nome = data['nome']

        if 'classificacao' in data:
            if data['classificacao'] not in ['high', 'mg1', 'mg2', 'low']:
                return jsonify({'erro': 'Classificação deve ser: high, mg1, mg2 ou low'}), 400
            material.classificacao = data['classificacao']

        if 'descricao' in data:
            material.descricao = data['descricao']

        if 'ativo' in data:
            material.ativo = data['ativo']

        if 'precos' in data:
            precos = data['precos']
            
            # Garantir tabelas de preço
            tabelas_preco = {t.nivel_estrelas: t for t in TabelaPreco.query.all()}
            
            # Mapa atual de preços do material
            precos_atuais = {p.tabela_preco.nivel_estrelas: p for p in material.precos if p.tabela_preco}
            
            for estrelas in [1, 2, 3]:
                preco_key = f'preco_{estrelas}_estrela'
                
                if preco_key in precos:
                    preco_valor_raw = precos[preco_key]
                    
                    # Se não existe a tabela para essas estrelas, skip (ou logar erro)
                    if estrelas not in tabelas_preco:
                        continue
                        
                    tabela = tabelas_preco[estrelas]

                    # Rejeitar valores inválidos
                    if preco_valor_raw is None or preco_valor_raw == '':
                        return jsonify({'erro': f'Preço para {estrelas} estrela(s) não pode estar vazio'}), 400

                    try:
                        preco_valor = float(preco_valor_raw)
                    except (ValueError, TypeError):
                        return jsonify({'erro': f'Preço para {estrelas} estrela(s) deve ser um número válido'}), 400

                    if preco_valor <= 0:
                        return jsonify({'erro': f'Preço para {estrelas} estrela(s) deve ser maior que zero'}), 400

                    # Atualizar ou Criar
                    if estrelas in precos_atuais:
                        # Atualizar existente
                        precos_atuais[estrelas].preco_por_kg = preco_valor
                    else:
                        # Criar novo
                        novo_preco = TabelaPrecoItem(
                            tabela_preco_id=tabela.id,
                            material_id=material.id,
                            preco_por_kg=preco_valor,
                            ativo=True
                        )
                        db.session.add(novo_preco)

        material.data_atualizacao = now_brasilia()
        db.session.commit()

        return jsonify({
            'mensagem': 'Material atualizado com sucesso',
            'material': material.to_dict()
        }), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao atualizar material: {str(e)}')
        return jsonify({'erro': f'Erro ao atualizar material: {str(e)}'}), 500

@bp.route('/<int:id>', methods=['DELETE'])
@admin_required
def deletar_material(id):
    try:
        material = MaterialBase.query.get(id)

        if not material:
            return jsonify({'erro': 'Material não encontrado'}), 404

        material.ativo = False
        db.session.commit()

        return jsonify({'mensagem': 'Material desativado com sucesso'}), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao deletar material: {str(e)}')
        return jsonify({'erro': f'Erro ao deletar material: {str(e)}'}), 500

@bp.route('/<int:id>/mesclar', methods=['POST'])
@admin_required
def mesclar_material(id):
    """Mescla o material de origem no destino, migrando todos os vínculos."""
    try:
        from sqlalchemy import text
        data = request.get_json() or {}
        destino_id = data.get('destino_id')

        if not destino_id:
            return jsonify({'erro': 'destino_id é obrigatório'}), 400
        if int(id) == int(destino_id):
            return jsonify({'erro': 'Material de origem e destino são iguais'}), 400

        origem = MaterialBase.query.get(id)
        destino = MaterialBase.query.get(destino_id)

        if not origem:
            return jsonify({'erro': 'Material de origem não encontrado'}), 404
        if not destino:
            return jsonify({'erro': 'Material de destino não encontrado'}), 404

        with db.engine.begin() as conn:
            # Tabelas sem restrição de unicidade — atualização direta
            for tabela in ('itens_solicitacao', 'solicitacoes_autorizacao_preco'):
                conn.execute(text(
                    f"UPDATE {tabela} SET material_id = :dest WHERE material_id = :src"
                ), {'dest': destino_id, 'src': id})

            # tabela_preco_itens — unique(tabela_preco_id, material_id)
            conn.execute(text("""
                DELETE FROM tabela_preco_itens
                WHERE material_id = :src
                  AND tabela_preco_id IN (
                      SELECT tabela_preco_id FROM tabela_preco_itens WHERE material_id = :dest
                  )
            """), {'src': id, 'dest': destino_id})
            conn.execute(text(
                "UPDATE tabela_preco_itens SET material_id = :dest WHERE material_id = :src"
            ), {'dest': destino_id, 'src': id})

            # fornecedor_tabela_precos — unique(fornecedor_id, material_id, versao)
            conn.execute(text("""
                DELETE FROM fornecedor_tabela_precos
                WHERE material_id = :src
                  AND (fornecedor_id, versao) IN (
                      SELECT fornecedor_id, versao FROM fornecedor_tabela_precos WHERE material_id = :dest
                  )
            """), {'src': id, 'dest': destino_id})
            conn.execute(text(
                "UPDATE fornecedor_tabela_precos SET material_id = :dest WHERE material_id = :src"
            ), {'dest': destino_id, 'src': id})

            # modelos_tabela_preco_itens — unique(modelo_id, material_id)
            conn.execute(text("""
                DELETE FROM modelos_tabela_preco_itens
                WHERE material_id = :src
                  AND modelo_id IN (
                      SELECT modelo_id FROM modelos_tabela_preco_itens WHERE material_id = :dest
                  )
            """), {'src': id, 'dest': destino_id})
            conn.execute(text(
                "UPDATE modelos_tabela_preco_itens SET material_id = :dest WHERE material_id = :src"
            ), {'dest': destino_id, 'src': id})

        origem.ativo = False
        db.session.commit()

        return jsonify({
            'mensagem': f'Material "{origem.nome}" mesclado em "{destino.nome}" com sucesso'
        }), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao mesclar material {id}: {str(e)}')
        return jsonify({'erro': f'Erro ao mesclar material: {str(e)}'}), 500


@bp.route('/importar-excel', methods=['POST'])
@admin_required
def importar_excel():
    try:
        if 'arquivo' not in request.files:
            # Fallback: se o frontend enviar com outro nome, pega o primeiro arquivo
            if len(request.files) > 0:
                key = next(iter(request.files))
                file = request.files[key]
                logger.info(f"Using fallback file key: {key}")
            else:
                logger.error(f"Upload failed: No files in request. Keys: {list(request.files.keys())}")
                return jsonify({'erro': 'Nenhum arquivo foi enviado'}), 400
        else:
            file = request.files['arquivo']

        if file.filename == '':
            return jsonify({'erro': 'Nome de arquivo inválido'}), 400

        df = pd.read_excel(file)

        # As colunas de preços agora são específicas para o cadastro de fornecedores
        # e não mais para a base geral de materiais.
        colunas_esperadas = ['Nome do Material', 'Classificação', 'Descrição']
        colunas_faltando = [col for col in colunas_esperadas if col not in df.columns]

        if colunas_faltando:
            return jsonify({'erro': f'Colunas faltando no Excel: {", ".join(colunas_faltando)}'}), 400

        tabelas_preco = {tab.nivel_estrelas: tab for tab in TabelaPreco.query.all()}

        if len(tabelas_preco) < 3:
            return jsonify({'erro': 'É necessário ter as 3 tabelas de preço cadastradas'}), 400

        materiais_criados = 0
        materiais_atualizados = 0
        erros = []

        # Mapa de conversão de classificações legadas
        mapa_classificacao = {
            'leve': 'high',
            'média': 'mg1',
            'media': 'mg1',
            'médio': 'mg1',
            'medio': 'mg1',
            'pesada': 'mg2',
            'pesado': 'mg2',
            'high': 'high',
            'mg1': 'mg1',
            'mg2': 'mg2',
            'low': 'low'
        }

        for index, row in df.iterrows():
            try:
                nome = str(row['Nome do Material']).strip()
                classificacao_raw = str(row['Classificação']).strip().lower()
                descricao = row.get('Descrição')
                if pd.isna(descricao) or str(descricao).strip() == 'nan':
                    descricao = ''
                else:
                    descricao = str(descricao).strip()

                # Tenta mapear, se não conseguir usa o valor original
                classificacao = mapa_classificacao.get(classificacao_raw, classificacao_raw)

                if classificacao not in ['high', 'mg1', 'mg2', 'low']:
                    erros.append(f"Linha {index+2}: Classificação inválida '{classificacao_raw}' (Esperado: High, MG1, MG2, Low)")
                    continue

                material = MaterialBase.query.filter_by(nome=nome).first()

                if not material:
                    codigo = gerar_codigo_automatico()
                    material = MaterialBase(
                        codigo=codigo,
                        nome=nome,
                        classificacao=classificacao,
                        descricao=descricao,
                        ativo=True
                    )
                    db.session.add(material)
                    db.session.flush()
                    materiais_criados += 1
                else:
                    # Atualiza apenas a classificação e descrição se o material já existe
                    material.classificacao = classificacao
                    material.descricao = descricao
                    materiais_atualizados += 1

            except Exception as e:
                erros.append(f"Linha {index+2}: {str(e)}")

        db.session.commit()

        return jsonify({
            'mensagem': 'Importação concluída',
            'materiais_criados': materiais_criados,
            'materiais_atualizados': materiais_atualizados,
            'erros': erros
        }), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f'Erro ao importar Excel: {str(e)}')
        return jsonify({'erro': f'Erro ao importar Excel: {str(e)}'}), 500

@bp.route('/exportar-excel', methods=['GET'])
@admin_required
def exportar_excel():
    try:
        materiais = MaterialBase.query.order_by(MaterialBase.codigo).all()

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Materiais'

        headers = ['Código', 'Nome do Material', 'Classificação', 'Descrição']
        ws.append(headers)

        header_fill = PatternFill(start_color='059669', end_color='059669', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')

        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center')

        for material in materiais:
            class_display = material.classificacao.upper() if material.classificacao in ['mg1', 'mg2'] else material.classificacao.capitalize()
            row_data = [
                material.codigo,
                material.nome,
                class_display,
                material.descricao or ''
            ]
            ws.append(row_data)

        for column in ws.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except (ValueError, TypeError, KeyError):
                    pass
            adjusted_width = min(max_length + 2, 50)
            ws.column_dimensions[column_letter].width = adjusted_width

        output = BytesIO()
        wb.save(output)
        output.seek(0)
        
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=f'materiais_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
        )

    except Exception as e:
        logger.error(f'Erro ao exportar Excel: {str(e)}')
        return jsonify({'erro': f'Erro ao exportar Excel: {str(e)}'}), 500

@bp.route('/modelo-importacao', methods=['GET'])
@admin_required
def modelo_importacao():
    try:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Materiais'

        headers = ['Nome do Material', 'Classificação', 'Descrição']
        ws.append(headers)

        header_fill = PatternFill(start_color='059669', end_color='059669', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')

        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center')

        exemplos = [
            ['SUCATA PROCESSADOR CERÂMICO A', 'high', 'Processador cerâmico tipo A'],
            ['SUCATA PLACA MÃE SERVIDOR', 'mg1', 'Placa mãe de servidor'],
            ['SUCATA DISCO RÍGIDO (HD)', 'mg2', 'HD sem placa lógica'],
            ['SUCATA HD SATA', 'low', 'HD SATA'],
        ]

        for exemplo in exemplos:
            ws.append(exemplo)

        for column in ws.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except (ValueError, TypeError, KeyError):
                    pass
            adjusted_width = min(max_length + 2, 50)
            ws.column_dimensions[column_letter].width = adjusted_width

        output = BytesIO()
        wb.save(output)
        output.seek(0)

        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='modelo_importacao_materiais.xlsx'
        )

    except Exception as e:
        logger.error(f'Erro ao gerar modelo: {str(e)}')
        return jsonify({'erro': f'Erro ao gerar modelo: {str(e)}'}), 500