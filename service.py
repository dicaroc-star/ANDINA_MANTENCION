"""Operaciones transaccionales sobre el esquema Oracle del alumno."""
import hashlib
import json
import re
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation

import oracledb
from schema import TABLES, ORDER_STATES, ROLE_NAMES, MANAGERS, columns, can_read, can_write
from security import hash_password

OWNER_EMAIL = 'dcaro@andinamantencion.cl'

def is_owner(user):
    return (user.get('correo', '').strip().lower() == OWNER_EMAIL
            and user.get('rol') == 'ADMINISTRADOR'
            and user.get('estado') == 'ACTIVO')

def can_manage_record(table, identifier, user):
    return (table in TABLES and user.get('estado')=='ACTIVO'
            and can_write(table,user.get('rol')))

class AppError(Exception):
    def __init__(self,message,status=400):
        super().__init__(message)
        self.status=status

def serial(value):
    if isinstance(value,(datetime,date)):
        return value.isoformat()
    if isinstance(value,Decimal):
        return str(value)
    raise TypeError(type(value).__name__)

def query(connection,sql,binds=None):
    with connection.cursor() as cursor:
        cursor.execute(sql,binds or {})
        names=[column[0].lower() for column in cursor.description]
        return [dict(zip(names,row)) for row in cursor.fetchall()]

def one(connection,sql,binds=None):
    rows=query(connection,sql,binds)
    return rows[0] if rows else None

def version(row):
    # Incluye el hash de la clave solo en el cálculo interno, nunca en la respuesta.
    return hashlib.sha256(json.dumps(row,sort_keys=True,default=serial).encode()).hexdigest()

def public_row(row):
    result={k:v for k,v in row.items() if k!='clave_hash'}
    result['__version']=version(row)
    return result

def validate(table,data,creating=False):
    if not isinstance(data,dict):
        raise AppError('Se esperaba un objeto JSON.')
    spec=TABLES[table]
    allowed={field['name'] for field in spec['fields']} | {'__version'}
    if table=='usuario':
        allowed.add('password')
    if set(data)-allowed:
        raise AppError('El formulario incluye campos no permitidos.')
    clean={}
    for field in spec['fields']:
        name=field['name']
        value=data.get(name,field.get('default') if creating else None)
        if value is None or value=='':
            if field['required']:
                raise AppError(f"Completa el campo {field['label']}.")
            clean[name]=None
            continue
        kind=field['kind']
        if kind in ('text','email','select'):
            if not isinstance(value,str):
                raise AppError(f"Valor inválido en {field['label']}.")
            value=value.strip()
            if not value and field['required']:
                raise AppError(f"Completa el campo {field['label']}.")
            if len(value)>field.get('length',100):
                raise AppError(f"{field['label']}: texto demasiado largo.")
            if kind=='select' and value not in field['options']:
                raise AppError(f"Estado o selección inválida en {field['label']}.")
            if kind=='email':
                value=value.lower()
                if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',value):
                    raise AppError('Escribe un correo válido.')
        elif kind in ('integer','ref','money'):
            try:
                if isinstance(value,bool):
                    raise ValueError()
                value=Decimal(str(value))
                if not value.is_finite():
                    raise ValueError()
                if kind!='money' and value!=value.to_integral_value():
                    raise ValueError()
                if kind=='money' and value!=value.quantize(Decimal('.01')):
                    raise ValueError()
                if not Decimal(str(field.get('minimum',1)))<=value<=Decimal(str(field.get('maximum',999999999999999999))):
                    raise ValueError()
                value=int(value) if kind!='money' else value
            except (ValueError,InvalidOperation):
                raise AppError(f"Número inválido en {field['label']}.")
        elif kind in ('date','datetime'):
            try:
                value=datetime.fromisoformat(value) if kind=='datetime' else datetime.combine(date.fromisoformat(value),datetime.min.time())
                if value.tzinfo is not None:
                    raise ValueError()
            except (ValueError,TypeError):
                raise AppError(f"Fecha inválida en {field['label']}.")
        clean[name]=value
    if table=='rol' and clean['nombre'] not in ROLE_NAMES:
        raise AppError('Usa ADMINISTRADOR, SUPERVISOR, TECNICO u OPERADOR. Los permisos están definidos para esos roles.')
    if table=='usuario' and (data.get('password') or creating):
        try:
            clean['clave_hash']=hash_password(data.get('password'))
        except ValueError as error:
            raise AppError(str(error))
    return clean

ORDER_NEXT={
 'PENDIENTE':{'ASIGNADA','CANCELADA'},
 'ASIGNADA':{'PENDIENTE','EN_PROCESO','CANCELADA'},
 'EN_PROCESO':{'FINALIZADA','CANCELADA'},
 'FINALIZADA':set(),'CANCELADA':set()
}

def check_dates(table,data,old=None):
    start,end=data.get('fecha_inicio'),data.get('fecha_fin')
    if table in ('orden_trabajo','intervencion') and end and (not start or end<start):
        raise AppError('La fecha de término requiere una fecha de inicio anterior o igual.')
    if table=='orden_trabajo':
        created=old['fecha_creacion'] if old else datetime.now()
        if start and start<created:
            raise AppError('El inicio no puede ser anterior a la creación de la orden.')
        state=data['estado']
        if old and state!=old['estado'] and state not in ORDER_NEXT[old['estado']]:
            raise AppError('Cambio de estado no permitido para esta orden.')
        if not old and state not in ('PENDIENTE','ASIGNADA'):
            raise AppError('Crea la orden como PENDIENTE o ASIGNADA; después registra su avance.')
        if state in ('EN_PROCESO','FINALIZADA') and not start:
            raise AppError('Registra la fecha de inicio de la orden.')
        if state=='FINALIZADA' and not end:
            raise AppError('Registra la fecha de término para finalizar la orden.')
    if table=='mantenimiento_preventivo':
        if data['estado']=='COMPLETADO' and not data.get('fecha_realizacion'):
            raise AppError('Registra la fecha de realización para completar el mantenimiento.')
        if data['estado']!='COMPLETADO' and data.get('fecha_realizacion'):
            raise AppError('La fecha de realización corresponde al estado COMPLETADO.')

class Service:
    def __init__(self,pool):
        self.pool=pool

    def user(self,connection,identifier):
        return one(connection,'''SELECT u.id_usuario,u.nombre,u.apellido,u.correo,u.estado,
                          r.nombre AS rol FROM usuario u JOIN rol r ON r.id_rol=u.id_rol
                          WHERE u.id_usuario=:id''',dict(id=identifier))

    def metadata(self,role,user=None):
        user = user or {}
        return {name:{**spec, 'columns':columns(name),
                      'writable':can_manage_record(name,None,user) and not (name=='incidencia' and role in MANAGERS),
                      'editable':can_manage_record(name,1,user)}
                for name,spec in TABLES.items() if can_read(name,role)}

    def list_rows(self,connection,table,role,page=1,search='',state='',user=None,*,priority=''):
        if table not in TABLES or not can_read(table,role):
            raise AppError('No tienes permiso para consultar este módulo.',403)
        spec=TABLES[table]
        priorities=next((f['options'] for f in spec['fields'] if f['name']=='prioridad'),()) if table=='incidencia' else ()
        parts,binds=[],{}
        if user is not None:
            scope=self.scope(table,user)
            if scope:
                parts.append(scope)
                binds['actor']=user['id_usuario']
        if search:
            names=[f['name'] for f in spec['fields'] if f['kind'] in ('text','email')]
            names.append(spec['pk'])
            # Búsqueda literal: % y _ no se interpretan como comodines.
            matches=[f"INSTR(LOWER(TO_CHAR({name})),:search)>0" for name in names]
            search_priority=search.strip().upper().replace('Í','I')
            if search_priority in priorities:
                matches.append('prioridad=:search_priority')
                binds['search_priority']=search_priority
            parts.append('('+' OR '.join(matches)+')')
            binds['search']=search.lower()[:150]
        if state:
            if not any(f['name']=='estado' for f in spec['fields']):
                raise AppError('Este módulo no tiene filtro de estado.')
            parts.append('estado=:state')
            binds['state']=state
        if priority:
            if priority not in priorities:
                raise AppError('Prioridad inválida para este módulo.')
            parts.append('prioridad=:priority')
            binds['priority']=priority
        where=' WHERE '+' AND '.join(parts) if parts else ''
        total=one(connection,f'SELECT COUNT(*) AS total FROM {table}'+where,binds)['total']
        names=columns(table)+(['clave_hash'] if table=='usuario' else [])
        rows=query(connection,f"SELECT {','.join(names)} FROM {table}{where} ORDER BY {spec['pk']} DESC OFFSET :skip ROWS FETCH NEXT 25 ROWS ONLY",{**binds,'skip':(page-1)*25})
        return dict(rows=[public_row(row) for row in rows],total=total,page=page)

    def scope(self,table,user):
        role=user['rol']
        if role in MANAGERS:
            return ''
        if role=='OPERADOR':
            return 'id_usuario=:actor' if table=='incidencia' else '1=0 AND :actor IS NOT NULL'
        if role=='TECNICO':
            orders='SELECT id_orden FROM orden_trabajo WHERE id_usuario_asignado=:actor'
            return {
                'incidencia':'(id_usuario=:actor OR id_incidencia IN (SELECT id_incidencia FROM orden_trabajo WHERE id_usuario_asignado=:actor))',
                'orden_trabajo':'id_usuario_asignado=:actor',
                'intervencion':'id_usuario=:actor AND id_orden IN ('+orders+')',
                'consumo_repuesto':'id_intervencion IN (SELECT id_intervencion FROM intervencion WHERE id_usuario=:actor AND id_orden IN ('+orders+'))',
                'mantenimiento_preventivo':'id_usuario_responsable=:actor',
                'historial_estado':'id_orden IN ('+orders+')'
            }.get(table,'')
        raise AppError('Rol no autorizado.',403)

    def lookups(self,connection,user=None):
        statements={
         'rol':"SELECT id_rol AS id,nombre AS label FROM rol ORDER BY nombre",
         'ubicacion':"SELECT id_ubicacion AS id,nombre AS label FROM ubicacion ORDER BY nombre",
         'activo':"SELECT id_activo AS id,codigo_activo,nombre,marca,modelo,codigo_activo||' · '||nombre AS label,estado,id_ubicacion,(SELECT MAX(v.fecha_fin) FROM intervencion v JOIN orden_trabajo o ON o.id_orden=v.id_orden JOIN incidencia i ON i.id_incidencia=o.id_incidencia WHERE i.id_activo=a.id_activo) AS ultima_mantencion,TO_CHAR(a.fecha_actualizacion,'DD/MM/YYYY') AS ultimo_registro FROM activo a ORDER BY codigo_activo",
         'usuario':"SELECT id_usuario AS id,nombre||' '||apellido AS label,estado FROM usuario ORDER BY nombre,apellido",
         'incidencia':"SELECT id_incidencia AS id,'#'||id_incidencia||' · '||SUBSTR(descripcion,1,90) AS label,estado,id_activo,prioridad FROM incidencia ORDER BY id_incidencia DESC",
         'orden_trabajo':"SELECT id_orden AS id,'Orden #'||id_orden||' · '||estado AS label,estado,id_usuario_asignado FROM orden_trabajo ORDER BY id_orden DESC",
         'intervencion':"SELECT id_intervencion AS id,'Intervención #'||id_intervencion||' · Orden #'||id_orden AS label,id_usuario,id_orden FROM intervencion ORDER BY id_intervencion DESC",
         'repuesto':"SELECT id_repuesto AS id,codigo_repuesto||' · '||nombre AS label,estado,stock_actual,precio_unitario FROM repuesto ORDER BY codigo_repuesto"
        }
        # Catálogos con búsqueda propia en pantalla; límite explícito para este proyecto académico.
        results={}
        for table,sql in statements.items():
            binds={}
            if user is not None and user['rol'] not in MANAGERS:
                role=user['rol']
                allowed={'activo','ubicacion','incidencia'} if role=='OPERADOR' else {'activo','ubicacion','incidencia','orden_trabajo','intervencion','repuesto','usuario'}
                if table not in allowed:
                    results[table]=[]
                    continue
                scope='id_usuario=:actor' if table=='usuario' else self.scope(table,user) if table not in ('activo','ubicacion') else ''
                if scope:
                    base,order=sql.rsplit(' ORDER BY ',1)
                    sql=base+' WHERE '+scope+' ORDER BY '+order
                    binds['actor']=user['id_usuario']
            results[table]=query(connection,sql+' FETCH FIRST 2001 ROWS ONLY',binds)
        if any(len(rows)>2000 for rows in results.values()):
            raise AppError('Un catálogo supera 2000 registros. Se requiere ampliar el selector con búsqueda paginada.',409)
        return results

    def public_asset(self,connection,code):
        if not isinstance(code,str) or not 1<=len(code.strip())<=30 or any(ord(char)<32 or ord(char)==127 for char in code):
            raise AppError('Código de activo inválido.',400)
        code=code.strip()
        asset=one(connection,'''SELECT a.id_activo,a.codigo_activo,a.nombre,a.marca,a.modelo,a.estado,
                    u.nombre AS ubicacion,TO_CHAR(a.fecha_actualizacion,'DD/MM/YYYY') AS ultimo_registro
                    FROM activo a LEFT JOIN ubicacion u ON u.id_ubicacion=a.id_ubicacion
                    WHERE a.codigo_activo=:code''',dict(code=code))
        if not asset:
            raise AppError('No se encontró el activo indicado por el QR.',404)
        history=query(connection,'''SELECT v.fecha_fin AS fecha,
                    COALESCE(v.trabajo_realizado,v.diagnostico,'Mantención registrada') AS descripcion
                    FROM intervencion v JOIN orden_trabajo o ON o.id_orden=v.id_orden
                    JOIN incidencia i ON i.id_incidencia=o.id_incidencia
                    WHERE i.id_activo=:id AND v.fecha_fin IS NOT NULL
                    ORDER BY v.fecha_fin DESC FETCH FIRST 10 ROWS ONLY''',dict(id=asset['id_activo']))
        asset['historial']=[{'fecha':serial(item['fecha']),'descripcion':str(item['descripcion'] or 'Mantención registrada')[:240]} for item in history]
        return asset

    def dashboard(self,connection,user=None):
        if user is not None and user['rol'] not in MANAGERS:
            actor=dict(actor=user['id_usuario'])
            role=user['rol']
            if role=='OPERADOR':
                states=query(connection,'SELECT estado,COUNT(*) AS total FROM incidencia WHERE id_usuario=:actor GROUP BY estado',actor)
                incidents=query(connection,'''SELECT i.id_incidencia,a.codigo_activo,i.descripcion,i.prioridad,i.estado,i.fecha_reporte
                    FROM incidencia i JOIN activo a ON a.id_activo=i.id_activo WHERE i.id_usuario=:actor
                    ORDER BY i.id_incidencia DESC FETCH FIRST 5 ROWS ONLY''',actor)
                return dict(role=role,estados=states,incidencias=incidents)
            if role=='TECNICO':
                states=query(connection,'SELECT estado,COUNT(*) AS total FROM orden_trabajo WHERE id_usuario_asignado=:actor GROUP BY estado',actor)
                orders=query(connection,'''SELECT o.id_orden,o.estado,i.prioridad,a.codigo_activo,i.descripcion
                    FROM orden_trabajo o JOIN incidencia i ON i.id_incidencia=o.id_incidencia JOIN activo a ON a.id_activo=i.id_activo
                    WHERE o.id_usuario_asignado=:actor AND o.estado NOT IN ('FINALIZADA','CANCELADA')
                    ORDER BY CASE i.prioridad WHEN 'CRITICA' THEN 1 WHEN 'ALTA' THEN 2 WHEN 'MEDIA' THEN 3 ELSE 4 END,o.id_orden
                    FETCH FIRST 10 ROWS ONLY''',actor)
                preventive=query(connection,'''SELECT m.id_mantenimiento,m.descripcion,m.fecha_programada,a.codigo_activo
                    FROM mantenimiento_preventivo m JOIN activo a ON a.id_activo=m.id_activo
                    WHERE m.id_usuario_responsable=:actor AND m.estado IN ('PROGRAMADO','EN_PROCESO')
                    ORDER BY m.fecha_programada FETCH FIRST 5 ROWS ONLY''',actor)
                return dict(role=role,estados=states,ordenes=orders,preventivos=preventive)
            raise AppError('Rol no autorizado.',403)
        stats={
         'Activos operativos':"SELECT COUNT(*) AS value FROM activo WHERE estado='OPERATIVO'",
         'Incidencias abiertas':"SELECT COUNT(*) AS value FROM incidencia WHERE estado IN ('REPORTADA','EN_REVISION','EN_PROCESO')",
         'Órdenes en proceso':"SELECT COUNT(*) AS value FROM orden_trabajo WHERE estado='EN_PROCESO'",
         'Preventivos programados':"SELECT COUNT(*) AS value FROM mantenimiento_preventivo WHERE estado='PROGRAMADO'",
         'Repuestos bajo mínimo':"SELECT COUNT(*) AS value FROM repuesto WHERE estado='ACTIVO' AND stock_actual<stock_minimo"
        }
        # CURRENT_DATE respeta la zona America/Santiago configurada en la sesión Oracle.
        today_value=one(connection,'SELECT CURRENT_DATE AS hoy FROM dual')['hoy']
        today=today_value.date() if isinstance(today_value,datetime) else date.fromisoformat(str(today_value)[:10])
        monday=today-timedelta(days=today.weekday())
        start=monday-timedelta(weeks=7)
        weeks=[dict(fecha=(start+timedelta(weeks=i)).isoformat(),total=0) for i in range(8)]
        for report in query(connection,'SELECT fecha_reporte FROM incidencia WHERE fecha_reporte >= :desde AND fecha_reporte < :hasta',
                            dict(desde=datetime.combine(start,datetime.min.time()),hasta=datetime.combine(today+timedelta(days=1),datetime.min.time()))):
            value=report['fecha_reporte']
            report_date=value.date() if isinstance(value,datetime) else date.fromisoformat(str(value)[:10])
            index=(report_date-start).days//7
            if 0<=index<8:weeks[index]['total']+=1
        return dict(stats={label:one(connection,sql)['value'] for label,sql in stats.items()},
                    semanas=weeks,
                    ordenes_estado=query(connection,'SELECT estado,COUNT(*) AS total FROM orden_trabajo GROUP BY estado'),
                    preventivos=query(connection,'''SELECT m.id_mantenimiento,m.descripcion,m.fecha_programada,a.codigo_activo
                     FROM mantenimiento_preventivo m JOIN activo a ON a.id_activo=m.id_activo
                     WHERE m.estado='PROGRAMADO' ORDER BY m.fecha_programada,m.id_mantenimiento FETCH FIRST 3 ROWS ONLY'''),
                    incidencias=query(connection,'''SELECT i.id_incidencia,a.codigo_activo,i.descripcion,i.prioridad,i.estado,i.fecha_reporte
                     FROM incidencia i JOIN activo a ON a.id_activo=i.id_activo ORDER BY i.id_incidencia DESC FETCH FIRST 5 ROWS ONLY'''))

    def save(self,connection,table,identifier,data,user):
        if not isinstance(data,dict):
            raise AppError('Se esperaba un formulario JSON.')
        role=user['rol']
        if not can_manage_record(table,identifier,user):
            raise AppError('No tienes permiso para guardar en este módulo.',403)
        spec=TABLES[table]
        pk=spec['pk']
        # Serializa administración de usuarios con una fila conocida: no requiere LOCK ANY TABLE.
        if table=='usuario':
            admin_role=one(connection,"SELECT id_rol FROM rol WHERE nombre='ADMINISTRADOR' FOR UPDATE WAIT 5")
            if not admin_role:
                raise AppError('Falta el rol ADMINISTRADOR. Revisa el modelo de datos.')
        old=None
        if identifier is not None:
            names=columns(table)+(['clave_hash'] if table=='usuario' else [])
            old=one(connection,f"SELECT {','.join(names)} FROM {table} WHERE {pk}=:id FOR UPDATE WAIT 5",dict(id=identifier))
            if not old:
                raise AppError('El registro ya no existe.',404)
            if data.get('__version')!=version(old):
                raise AppError('El registro cambió desde que lo abriste. Actualiza la lista y vuelve a editar.',409)
        clean=validate(table,data,creating=old is None)
        check_dates(table,clean,old)
        if table=='incidencia':
            if old is None and role in MANAGERS:
                raise AppError('Los reportes de fallas corresponden al técnico u operador.',403)
            if role not in MANAGERS:
                if old and (old['id_usuario']!=user['id_usuario'] or old['estado']!='REPORTADA'):
                    raise AppError('Solo puedes editar tus incidencias mientras estén REPORTADAS.',403)
                if clean['estado']!='REPORTADA':
                    raise AppError('El supervisor gestiona el estado de las incidencias.',403)
            if old is None:
                clean['id_usuario']=user['id_usuario']
        if table=='intervencion':
            if old and clean['id_orden']!=old['id_orden']:
                raise AppError('No se puede trasladar una intervención a otra orden.')
            order=self.require(connection,'orden_trabajo',clean['id_orden'],lock=True)
            if order['estado']!='EN_PROCESO':
                raise AppError('La orden debe estar EN_PROCESO para registrar o editar intervenciones.')
            if role=='TECNICO' and (order['id_usuario_asignado']!=user['id_usuario'] or (old and old['id_usuario']!=user['id_usuario'])):
                raise AppError('Solo puedes intervenir órdenes asignadas a ti y editar tus propias intervenciones.',403)
            if old is None:
                clean['id_usuario']=user['id_usuario']
        if table=='consumo_repuesto':
            if old and clean['id_intervencion']!=old['id_intervencion']:
                raise AppError('No se puede trasladar un consumo a otra intervención.')
            intervention=self.require(connection,'intervencion',clean['id_intervencion'])
            order=self.require(connection,'orden_trabajo',intervention['id_orden'],lock=True)
            if order['estado']!='EN_PROCESO':
                raise AppError('La orden debe estar EN_PROCESO para registrar o corregir consumos.')
            if role=='TECNICO' and (intervention['id_usuario']!=user['id_usuario'] or order['id_usuario_asignado']!=user['id_usuario']):
                raise AppError('Solo puedes registrar consumos de tus intervenciones en órdenes asignadas a ti.',403)
            self.adjust_stock(connection,clean,old)
        # Verifica referencias y usuarios activos, sin aceptar nombres de tabla del cliente.
        for field in spec['fields']:
            if field['kind']=='ref':
                target=self.require(connection,field['table'],clean[field['name']])
                if field['table']=='usuario' and target['estado']!='ACTIVO':
                    raise AppError('El usuario seleccionado está inactivo.')
        if table=='rol' and old and clean['nombre']!=old['nombre']:
            assigned=one(connection,'SELECT COUNT(*) AS total FROM usuario WHERE id_rol=:id',dict(id=identifier))['total']
            if assigned:
                raise AppError('Este rol tiene usuarios asociados. No se puede cambiar su nombre y alterar sus permisos.')
        if table=='usuario':
            target_role=self.require(connection,'rol',clean['id_rol'])['nombre']
            if old and old['correo'].strip().lower() == OWNER_EMAIL:
                if (clean['correo'].strip().lower() != OWNER_EMAIL
                        or clean['estado'] != 'ACTIVO' or target_role != 'ADMINISTRADOR'):
                    raise AppError('La cuenta propietaria debe conservar su correo, estado activo y rol administrador.')
            if target_role not in ROLE_NAMES:
                raise AppError('El rol seleccionado no tiene permisos definidos.')
            if old and old['estado']=='ACTIVO':
                previous_role=self.require(connection,'rol',old['id_rol'])['nombre']
                if previous_role=='ADMINISTRADOR' and old['clave_hash'].startswith('pbkdf2_sha256$') and (clean['estado']!='ACTIVO' or target_role!='ADMINISTRADOR'):
                    count=one(connection,"SELECT COUNT(*) AS total FROM usuario u JOIN rol r ON r.id_rol=u.id_rol WHERE u.estado='ACTIVO' AND r.nombre='ADMINISTRADOR' AND u.clave_hash LIKE 'pbkdf2_sha256$%'")['total']
                    if count<=1:
                        raise AppError('Debe quedar al menos un administrador activo.')
        with connection.cursor() as cursor:
            if old is None:
                output=cursor.var(oracledb.NUMBER)
                cursor.execute(f"INSERT INTO {table} ({','.join(clean)}) VALUES ({','.join(':'+key for key in clean)}) RETURNING {pk} INTO :new_id",{**clean,'new_id':output})
                identifier=int(output.getvalue()[0])
            else:
                cursor.execute(f"UPDATE {table} SET {','.join(key+'=:'+key for key in clean)} WHERE {pk}=:record_id",{**clean,'record_id':identifier})
            if table=='orden_trabajo' and (old is None or old['estado']!=clean['estado']):
                cursor.execute('''INSERT INTO historial_estado (id_orden,id_usuario,estado_anterior,estado_nuevo,observaciones)
                 VALUES (:order_id,:user_id,:previous,:next,:note)''',dict(order_id=identifier,user_id=user['id_usuario'],previous=old['estado'] if old else None,next=clean['estado'],note='Cambio registrado desde AndinaMantención.'))
        return identifier

    def delete_user(self,connection,identifier,user):
        if user['rol']!='ADMINISTRADOR':
            raise AppError('Solo el administrador puede eliminar usuarios.',403)
        if identifier==user['id_usuario']:
            raise AppError('No puedes eliminar tu propia cuenta.',409)
        one(connection,"SELECT id_rol FROM rol WHERE nombre='ADMINISTRADOR' FOR UPDATE WAIT 5")
        actor=self.user(connection,user['id_usuario'])
        if not actor or actor['rol']!='ADMINISTRADOR' or actor['estado']!='ACTIVO':
            raise AppError('No tienes permiso para eliminar usuarios.',403)
        target=self.require(connection,'usuario',identifier,lock=True)
        if target['correo'].strip().lower()==OWNER_EMAIL:
            raise AppError('La cuenta propietaria está protegida.',409)
        # Reject all dependent records, including foreign keys with cascade rules.
        refs=query(connection,"""SELECT c.table_name, cc.column_name
            FROM user_constraints c JOIN user_cons_columns cc ON cc.constraint_name=c.constraint_name
            JOIN user_constraints p ON p.constraint_name=c.r_constraint_name
            WHERE c.constraint_type='R' AND c.r_owner=USER AND p.table_name='USUARIO'""")
        for ref in refs:
            table=ref['table_name'].replace('"','""')
            column=ref['column_name'].replace('"','""')
            if one(connection,f'SELECT COUNT(*) AS total FROM "{table}" WHERE "{column}"=:id',dict(id=identifier))['total']:
                raise AppError('El usuario tiene registros asociados. Desactívalo para conservar el historial.',409)
        with connection.cursor() as cursor:
            cursor.execute('DELETE FROM usuario WHERE id_usuario=:id',dict(id=identifier))

    def require(self,connection,table,identifier,lock=False):
        # Solamente se llama con constantes internas o referencias del contrato.
        names=columns(table)
        row=one(connection,f"SELECT {','.join(names)} FROM {table} WHERE {TABLES[table]['pk']}=:id"+(' FOR UPDATE WAIT 5' if lock else ''),dict(id=identifier))
        if not row:
            raise AppError(f'No existe el registro seleccionado en {TABLES[table]["title"]}.')
        return row

    def adjust_stock(self,connection,data,old):
        deltas={data['id_repuesto']:-data['cantidad']}
        if old:
            deltas[old['id_repuesto']]=deltas.get(old['id_repuesto'],0)+old['cantidad']
        for identifier in sorted(deltas):
            row=self.require(connection,'repuesto',identifier,lock=True)
            delta=deltas[identifier]
            if identifier==data['id_repuesto'] and row['estado']!='ACTIVO':
                raise AppError('El repuesto seleccionado está inactivo.')
            balance=row['stock_actual']+delta
            if balance<0:
                raise AppError(f'Stock insuficiente para {row["codigo_repuesto"]}: disponible {row["stock_actual"]}.',409)
            if balance>9999999999:
                raise AppError('El stock resultante supera el máximo permitido.')
            with connection.cursor() as cursor:
                cursor.execute('UPDATE repuesto SET stock_actual=:balance WHERE id_repuesto=:id',dict(balance=balance,id=identifier))
