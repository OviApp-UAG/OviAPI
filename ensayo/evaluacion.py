"""Decisión «pasó / falló / no ejecutada / pendiente» del ensayo de concurrencia.

Sin dependencias de Django ni de red: recibe respuestas ya recogidas por el conductor
(``tools/ensayo_concurrencia.py``) y devuelve ``Resultado``. Así la lógica que decide se
prueba con datos sembrados (``ensayo/tests.py``).

Una respuesta normalizada es un dict con ``estado_http`` (int o None), ``x_request_id``
(str o None), ``cuerpo`` (dict o None) y ``error`` (texto de transporte o None).
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field

PASO = 'PASÓ'
FALLO = 'FALLÓ'
NO_EJECUTADA = 'NO EJECUTADA EN ESTE MODO'
PENDIENTE = 'PENDIENTE'
INFORMATIVO = 'INFORMATIVO'

MODO_GTHREAD = 'gthread'
MODO_HILOS = 'hilos'


@dataclass
class Resultado:
    clave: str
    nombre: str
    casos: list
    estado: str
    esperado: str
    observado: str
    concurrencia: dict = field(default_factory=dict)
    defectos: list = field(default_factory=list)
    canario: bool = False
    detalle: dict = field(default_factory=dict)

    def como_dict(self):
        return asdict(self)


def datos_de(respuesta):
    cuerpo = respuesta.get('cuerpo')
    if isinstance(cuerpo, dict) and cuerpo.get('success') is True:
        return cuerpo.get('data')
    return None


def codigo_error(respuesta):
    cuerpo = respuesta.get('cuerpo')
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get('error'), dict):
        return cuerpo['error'].get('code')
    return None


def detalles_error(respuesta):
    cuerpo = respuesta.get('cuerpo')
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get('error'), dict):
        return cuerpo['error'].get('details')
    return None


def request_id_meta(respuesta):
    cuerpo = respuesta.get('cuerpo')
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get('meta'), dict):
        return cuerpo['meta'].get('request_id')
    return None


def describir(respuesta):
    if respuesta.get('error'):
        return f"error de transporte: {respuesta['error']}"
    codigo = codigo_error(respuesta)
    return f"HTTP {respuesta.get('estado_http')}" + (f' {codigo}' if codigo else '')


def resumen_estados(respuestas):
    conteo = Counter(describir(r) for r in respuestas)
    return ', '.join(f'{n}× {texto}' for texto, n in sorted(conteo.items()))


def defectos_request_id(respuestas):
    """X-Request-ID igual a meta.request_id, presente y sin repetidos."""
    defectos = []
    vistos = Counter()
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('error'):
            continue
        encabezado = respuesta.get('x_request_id')
        meta = request_id_meta(respuesta)
        if not encabezado or encabezado != meta:
            defectos.append(f'petición {indice}: X-Request-ID={encabezado!r} distinto de meta.request_id={meta!r}')
        if encabezado:
            vistos[encabezado] += 1
    for valor, veces in vistos.items():
        if veces > 1:
            defectos.append(f'request_id {valor} repetido en {veces} respuestas')
    return defectos


# ---------------------------------------------------------------- identidad y conexiones


def defectos_identidad(pares):
    """pares: [(solicitud, respuesta)]; solicitud con cuenta, rancho, marca, vinculado."""
    defectos = []
    for indice, (solicitud, respuesta) in enumerate(pares):
        if respuesta.get('error') or respuesta.get('estado_http') != 200:
            defectos.append(f'petición {indice}: {describir(respuesta)}')
            continue
        datos = datos_de(respuesta) or {}
        prefijo = f"petición {indice} ({solicitud['cuenta']}→{solicitud['rancho']})"
        if datos.get('marca') != solicitud['marca']:
            defectos.append(f"{prefijo}: trae la marca {datos.get('marca')!r} de otra petición")
        for campo in ('cuenta_inicio', 'cuenta_final', 'cuenta_bd'):
            if datos.get(campo) != solicitud['cuenta']:
                defectos.append(f'{prefijo}: {campo}={datos.get(campo)!r} (mezcla de cuenta)')
        for campo in ('rancho_inicio', 'rancho_final'):
            if datos.get(campo) != solicitud['rancho']:
                defectos.append(f'{prefijo}: {campo}={datos.get(campo)!r} (mezcla de rancho)')
        if datos.get('rancho_vinculado') is not solicitud['vinculado']:
            defectos.append(f"{prefijo}: rancho_vinculado={datos.get('rancho_vinculado')!r}, se esperaba {solicitud['vinculado']}")
        meta = request_id_meta(respuesta)
        if not (datos.get('request_id_inicio') == datos.get('request_id_final') == meta == respuesta.get('x_request_id')):
            defectos.append(f'{prefijo}: request_id inconsistente dentro de la respuesta')
        if datos.get('backend_pid_inicio') != datos.get('backend_pid_final'):
            defectos.append(f'{prefijo}: la conexión a PostgreSQL cambió a mitad de la petición')
    defectos.extend(defectos_request_id([r for _, r in pares]))
    return defectos


def defectos_conexion_compartida(datos_respuestas):
    """Una conexión (pid de backend) usada a la vez por dos hilos distintos indica cursor compartido."""
    por_backend = defaultdict(list)
    for datos in datos_respuestas:
        if not datos or 'backend_pid_inicio' not in datos:
            continue
        por_backend[datos['backend_pid_inicio']].append(
            ((datos['pid'], datos['hilo']), datos['t_inicio'], datos['t_fin'])
        )
    defectos = []
    for backend, usos in por_backend.items():
        usos.sort(key=lambda uso: uso[1])
        for i, (dueno, inicio, fin) in enumerate(usos):
            for otro, otro_inicio, otro_fin in usos[i + 1:]:
                if otro_inicio >= fin:
                    break
                if otro != dueno and otro_inicio < fin and inicio < otro_fin:
                    defectos.append(
                        f'conexión PostgreSQL pid={backend} usada a la vez por los hilos {dueno} y {otro}'
                    )
    return defectos


def reparto(datos_respuestas):
    hilos = defaultdict(set)
    for datos in datos_respuestas:
        if datos and 'pid' in datos and 'hilo' in datos:
            hilos[datos['pid']].add(datos['hilo'])
    return {pid: len(conjunto) for pid, conjunto in sorted(hilos.items())}


def evaluar_reparto(datos_respuestas, modo, procesos=2, hilos=2, concurrencia=None):
    observado_dict = reparto(datos_respuestas)
    observado = (
        f'{len(observado_dict)} proceso(s); hilos distintos por proceso: '
        + (', '.join(f'pid {pid}: {n}' for pid, n in observado_dict.items()) or 'ninguno')
    )
    base = dict(
        clave='reparto', nombre='Reparto real entre procesos e hilos', casos=['SRS §1.3.1'],
        concurrencia=concurrencia or {}, detalle={'hilos_por_pid': {str(k): v for k, v in observado_dict.items()}},
    )
    if modo != MODO_GTHREAD:
        return Resultado(
            **base, estado=NO_EJECUTADA,
            esperado=f'≥ {procesos} procesos con ≥ {hilos} hilos cada uno (solo en modo gthread)',
            observado=observado + '. El servidor de hilos tiene un solo proceso: no acredita gthread.',
        )
    suficientes = [pid for pid, n in observado_dict.items() if n >= hilos]
    estado = PASO if len(suficientes) >= procesos else FALLO
    defectos = [] if estado == PASO else [
        f'El ensayo no acredita el perfil {procesos}×{hilos}: solo {len(suficientes)} proceso(s) con ≥ {hilos} hilos.'
    ]
    return Resultado(
        **base, estado=estado, defectos=defectos,
        esperado=f'≥ {procesos} procesos con ≥ {hilos} hilos cada uno', observado=observado,
    )


def evaluar_identidad(pares, concurrencia=None):
    defectos = defectos_identidad(pares)
    defectos.extend(defectos_conexion_compartida([datos_de(r) for _, r in pares]))
    combinaciones = Counter(f"{s['cuenta']}→{s['rancho'][-1]}" for s, _ in pares)
    return Resultado(
        clave='identidad_ab', nombre='Identidad A/B por petición con peticiones intercaladas',
        casos=['A-03 (parte ejecutable)', 'SRS §1.3.1'],
        estado=PASO if not defectos else FALLO,
        esperado=('Cada respuesta trae su propia marca, cuenta, rancho y request_id; X-Request-ID = '
                  'meta.request_id sin repetidos; ninguna conexión PostgreSQL compartida entre hilos'),
        observado=(f'{len(pares)} peticiones ({resumen_estados([r for _, r in pares])}); '
                   f'combinaciones {dict(combinaciones)}; {len(defectos)} defecto(s)'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_conexiones(muestras_durante, muestra_despues, limite_durante, limite_despues, concurrencia=None):
    maximo = max(muestras_durante) if muestras_durante else None
    defectos = []
    if maximo is None:
        defectos.append('No se obtuvo ninguna muestra de conexiones durante la carga.')
    elif maximo > limite_durante:
        defectos.append(f'Durante la carga hubo {maximo} conexiones de la aplicación (> {limite_durante}).')
    if muestra_despues is None:
        defectos.append('No se obtuvo la muestra de conexiones posterior a la carga.')
    elif muestra_despues > limite_despues:
        defectos.append(f'Después de la carga quedaron {muestra_despues} conexiones abiertas (> {limite_despues}).')
    return Resultado(
        clave='conexiones', nombre='Conexiones abiertas por la aplicación (pg_stat_activity)',
        casos=['SRS §1.3.1'], estado=PASO if not defectos else FALLO,
        esperado=f'Durante ≤ {limite_durante}; después ≤ {limite_despues} (incluye la conexión de la propia consulta)',
        observado=f'máximo durante = {maximo} en {len(muestras_durante)} muestras; después = {muestra_despues}',
        concurrencia=concurrencia or {}, defectos=defectos,
        detalle={'muestras_durante': list(muestras_durante), 'despues': muestra_despues},
    )


# ---------------------------------------------------------------- idempotencia, versión, unicidad


def defectos_respuestas_identicas(respuestas):
    defectos = []
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('error') or respuesta.get('estado_http') != 200:
            defectos.append(f'envío {indice}: {describir(respuesta)} (se esperaba HTTP 200)')
    datos = [datos_de(r) for r in respuestas if r.get('estado_http') == 200]
    distintos = {repr(sorted(d.items())) if isinstance(d, dict) else repr(d) for d in datos}
    if len(distintos) > 1:
        defectos.append(f'{len(distintos)} resultados distintos para la misma operación (se esperaba 1)')
    defectos.extend(defectos_request_id(respuestas))
    return defectos


def defectos_todos_con_error(respuestas, estado, codigo):
    defectos = []
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('estado_http') != estado or codigo_error(respuesta) != codigo:
            defectos.append(f'envío {indice}: {describir(respuesta)} (se esperaba HTTP {estado} {codigo})')
    defectos.extend(defectos_request_id(respuestas))
    return defectos


def defectos_conteos(observados, esperados, contexto):
    return [
        f'{contexto}: {clave} = {observados.get(clave)!r}, se esperaba {valor!r}'
        for clave, valor in esperados.items() if observados.get(clave) != valor
    ]


def evaluar_idempotencia(rondas, conteos, esperados_conteos, crias_esperadas=2, concurrencia=None):
    todas = [r for ronda in rondas for r in ronda]
    defectos = defectos_respuestas_identicas(todas)
    datos = next((datos_de(r) for r in todas if r.get('estado_http') == 200), None) or {}
    crias = datos.get('crias') or []
    if len(crias) != crias_esperadas or len({c.get('animal_id') for c in crias}) != crias_esperadas:
        defectos.append(f'el acuse trae {len(crias)} crías con identidades distintas; se esperaban {crias_esperadas}')
    defectos.extend(defectos_conteos(conteos, esperados_conteos, 'conteo en base'))
    return Resultado(
        clave='a06_idempotencia', nombre='Parto de dos crías reenviado en simultáneo (misma operación)',
        casos=['A-06', 'RNF-07', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado=(f'{len(todas)} respuestas HTTP 200 idénticas; 1 parto, {crias_esperadas} crías, '
                  '1 operación por cuenta'),
        observado=(f'{resumen_estados(todas)}; parto {datos.get("parto_id")}, versión {datos.get("parto_version")}; '
                   f'conteos {conteos}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_conflicto_idempotencia(respuestas, conteos_antes, conteos_despues, concurrencia=None):
    defectos = defectos_todos_con_error(respuestas, 409, 'IDEMPOTENCY_CONFLICT')
    if conteos_antes != conteos_despues:
        defectos.append(f'cambiaron filas: antes {conteos_antes}, después {conteos_despues}')
    return Resultado(
        clave='a06_otro_contenido', nombre='Misma operación con otro contenido',
        casos=['A-06', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado='Todas HTTP 409 IDEMPOTENCY_CONFLICT; sin filas nuevas ni cambios al primer resultado',
        observado=f'{resumen_estados(respuestas)}; totales sin cambio = {conteos_antes == conteos_despues}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_rollback(respuestas, conteos_antes, conteos_despues, conteos_operacion, concurrencia=None):
    defectos = defectos_todos_con_error(respuestas, 400, 'VALIDATION_ERROR')
    if conteos_antes != conteos_despues:
        defectos.append(f'quedaron filas de un parto rechazado: antes {conteos_antes}, después {conteos_despues}')
    defectos.extend(defectos_conteos(conteos_operacion, {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0}, 'parto rechazado'))
    return Resultado(
        clave='a06_rollback', nombre='Parto cuya segunda cría es inválida a mitad de la transacción',
        casos=['A-06', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado='Todas HTTP 400 VALIDATION_ERROR; cero filas nuevas (ni parto, ni primera cría, ni operación)',
        observado=f'{resumen_estados(respuestas)}; totales sin cambio = {conteos_antes == conteos_despues}; {conteos_operacion}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_operacion_por_cuenta(respuesta_otra_cuenta, datos_primera, concurrencia=None):
    defectos = []
    datos = datos_de(respuesta_otra_cuenta) or {}
    if respuesta_otra_cuenta.get('estado_http') != 200:
        defectos.append(f'la otra cuenta recibió {describir(respuesta_otra_cuenta)}')
    elif datos.get('parto_id') == (datos_primera or {}).get('parto_id'):
        defectos.append('la otra cuenta recibió el acuse del parto de A (mezcla entre cuentas)')
    return Resultado(
        clave='a06_por_cuenta', nombre='Mismo operation_id desde otra cuenta y rancho',
        casos=['ADR-005', 'A-03 (parte ejecutable)'], estado=PASO if not defectos else FALLO,
        esperado='HTTP 200 con un parto propio de B; la unicidad es por cuenta y operation_id',
        observado=f'{describir(respuesta_otra_cuenta)}; parto B {datos.get("parto_id")} vs parto A {(datos_primera or {}).get("parto_id")}',
        concurrencia=concurrencia or {}, defectos=defectos,
    )


def indices_ganadores(respuestas):
    return [i for i, r in enumerate(respuestas) if r.get('estado_http') in (200, 201)]


def evaluar_version(respuestas, valores, version_inicial, final, concurrencia=None):
    defectos = []
    ganan = indices_ganadores(respuestas)
    if len(ganan) != 1:
        defectos.append(f'{len(ganan)} escrituras confirmadas con la misma base_version (se esperaba exactamente 1)')
    for indice, respuesta in enumerate(respuestas):
        if indice not in ganan and (respuesta.get('estado_http') != 409 or codigo_error(respuesta) != 'VERSION_CONFLICT'):
            defectos.append(f'escritura {indice}: {describir(respuesta)} (se esperaba 200 o 409 VERSION_CONFLICT)')
    defectos.extend(defectos_request_id(respuestas))
    if final.get('version') != version_inicial + 1:
        defectos.append(f"versión final {final.get('version')}, se esperaba {version_inicial + 1}")
    if len(ganan) == 1:
        if final.get('observations') != valores[ganan[0]]:
            defectos.append('el valor final no es el de la única escritura confirmada («último gana» ciego)')
    return Resultado(
        clave='a24_mismo_campo', nombre='Ediciones simultáneas del mismo campo con la misma versión',
        casos=['A-24', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado=f'1 HTTP 200 y {len(respuestas) - 1} HTTP 409 VERSION_CONFLICT; versión final {version_inicial + 1}',
        observado=f'{resumen_estados(respuestas)}; versión final {final.get("version")}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_campo_independiente(respuesta_obsoleta, antes, despues, respuesta_vigente, concurrencia=None):
    """update_versioned no combina campos: un cambio con versión vieja debe ser 409, sin sobrescribir."""
    defectos = []
    if respuesta_obsoleta.get('estado_http') != 409 or codigo_error(respuesta_obsoleta) != 'VERSION_CONFLICT':
        defectos.append(f'cambio de otro campo con versión vieja: {describir(respuesta_obsoleta)} (se esperaba 409 VERSION_CONFLICT)')
    if despues != antes:
        defectos.append(f'el registro cambió pese al conflicto: antes {antes}, después {despues}')
    datos = datos_de(respuesta_vigente) or {}
    if respuesta_vigente.get('estado_http') != 200:
        defectos.append(f'reenvío con versión vigente: {describir(respuesta_vigente)}')
    elif datos.get('observations') != antes.get('observations') or datos.get('version') != antes.get('version', 0) + 1:
        defectos.append('el reenvío con versión vigente no conservó el campo ganador o no incrementó la versión')
    return Resultado(
        clave='a24_campo_independiente', nombre='Edición de otro campo con versión vieja',
        casos=['A-24', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado=('409 VERSION_CONFLICT visible sin sobrescribir (ADR-005: sin combinación automática); '
                  'al reenviar con la versión vigente se aplica y conserva el cambio ganador'),
        observado=f'versión vieja → {describir(respuesta_obsoleta)}; vigente → {describir(respuesta_vigente)}',
        concurrencia=concurrencia or {}, defectos=defectos,
    )


# ---------------------------------------------------------------- auditoría (API-055)


def evaluar_auditoria_version(eventos, version_inicial, valor_inicial, valor_ganador, actor_ganador, campo,
                              concurrencia=None):
    """Tras N ediciones simultáneas del mismo campo: un solo evento UPDATE, versión v → v+1."""
    defectos = []
    actualizaciones = [e for e in eventos if e.get('action') == 'UPDATE']
    if len(actualizaciones) != 1:
        defectos.append(f'{len(actualizaciones)} eventos UPDATE tras la carrera (se esperaba exactamente 1)')
    if actualizaciones:
        evento = actualizaciones[0]
        esperado = [{'field': campo, 'before': valor_inicial, 'after': valor_ganador}]
        if (evento.get('before_version'), evento.get('after_version')) != (version_inicial, version_inicial + 1):
            defectos.append(f"versiones del evento {evento.get('before_version')} → {evento.get('after_version')} "
                            f'(se esperaba {version_inicial} → {version_inicial + 1})')
        if evento.get('changes') != esperado:
            defectos.append(f"cambios registrados {evento.get('changes')!r} (se esperaba {esperado!r})")
        if evento.get('actor_type') != 'USER' or evento.get('actor') != actor_ganador:
            defectos.append(f"actor {evento.get('actor_type')}/{evento.get('actor')!r} (se esperaba la cuenta ganadora {actor_ganador!r})")
        if evento.get('reason') != '':
            defectos.append('la edición ordinaria guardó un motivo que nadie escribió')
        if not evento.get('request_id') or not str(evento.get('scope', '')).startswith('ranch:'):
            defectos.append('el evento no conserva request_id o ámbito de rancho')
    return Resultado(
        clave='auditoria_version', nombre='Auditoría de ediciones simultáneas del mismo campo',
        casos=['RNF-08', 'RF-19', 'A-24'], estado=PASO if not defectos else FALLO,
        esperado=(f'Exactamente 1 evento UPDATE con versión {version_inicial} → {version_inicial + 1}, '
                  'el cambio del ganador, su actor, ámbito y request_id; sin motivo inventado'),
        observado=(f'{len(actualizaciones)} evento(s) UPDATE; '
                   + (f"versión {actualizaciones[0].get('before_version')} → {actualizaciones[0].get('after_version')}, "
                      f"actor {actualizaciones[0].get('actor')}" if actualizaciones else 'sin eventos')),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_auditoria_parto(eventos, parto_id, operation_id, actor, motivo, concurrencia=None, *, hecho,
                            instante_esperado):
    """Tras los reenvíos del mismo parto: un solo evento de alta con la operación causante.

    ``hecho``: fecha y hora efectivas del parto tal como quedaron en la base;
    ``instante_esperado``: la hora enviada, como instante UTC, o None si se envió sin hora.
    """
    defectos = []
    altas = [e for e in eventos if e.get('action') == 'BIRTH_CREATED']
    if len(eventos) != 1 or len(altas) != 1:
        defectos.append(f'{len(eventos)} eventos del parto, {len(altas)} BIRTH_CREATED (se esperaba exactamente 1)')
    if altas:
        evento = altas[0]
        if evento.get('resource_id') != parto_id:
            defectos.append('el evento no referencia al parto confirmado')
        if (evento.get('before_version'), evento.get('after_version')) != (None, 1):
            defectos.append(f"versiones {evento.get('before_version')} → {evento.get('after_version')} (se esperaba null → 1)")
        if evento.get('operation_id') != operation_id:
            defectos.append(f"operación {evento.get('operation_id')} (se esperaba {operation_id})")
        if evento.get('actor_type') != 'USER' or evento.get('actor') != actor:
            defectos.append(f"actor {evento.get('actor')!r} (se esperaba {actor!r})")
        if evento.get('reason') != motivo:
            defectos.append(f"motivo {evento.get('reason')!r} (se esperaba el escrito: {motivo!r})")
        if not isinstance(hecho, dict):
            defectos.append('no se pudo leer el parto para comparar su fecha y hora efectivas')
        else:
            for campo in ('effective_date', 'effective_time'):
                if campo not in evento or evento[campo] != hecho.get(campo):
                    defectos.append(f'{campo} del evento {evento.get(campo)!r} ≠ {campo} del parto {hecho.get(campo)!r}')
            if hecho.get('effective_time') != instante_esperado:
                defectos.append(f"hora efectiva del parto {hecho.get('effective_time')!r} (se envió {instante_esperado!r})")
    horas = [e.get('effective_time') for e in altas]
    return Resultado(
        clave='auditoria_parto', nombre='Auditoría del parto reenviado en simultáneo',
        casos=['RNF-08', 'RNF-07', 'A-06'], estado=PASO if not defectos else FALLO,
        esperado=('Exactamente 1 evento BIRTH_CREATED, versión null → 1, con la operación, el actor y el motivo '
                  'escritos, y la misma fecha y hora efectivas que el parto (la hora enviada, o ausente si no se envió)'),
        observado=(f'{len(eventos)} evento(s) del parto; acciones {[e.get("action") for e in eventos]}; '
                   f'hora efectiva del evento {horas}; del parto {(hecho or {}).get("effective_time")!r}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def informar_privilegios_auditoria(privilegios, concurrencia=None):
    """No pasa ni falla: deja a la vista si la cuenta podría saltarse la inmutabilidad."""
    privilegios = privilegios or {}
    riesgos = [nombre for nombre, valor in privilegios.items() if valor]
    return Resultado(
        clave='auditoria_privilegios', nombre='Privilegios de la cuenta de base de datos sobre la auditoría',
        casos=['RNF-08', 'API-055', 'OPS'], estado=INFORMATIVO,
        esperado=('En el despliegue: ni superusuario, ni dueña de core_auditoria ni de sus funciones, y sin '
                  'TRUNCATE (pendiente de OPS). Aquí solo se informa'),
        observado=(f'{privilegios}; '
                   + (f'la cuenta puede saltarse la inmutabilidad por: {", ".join(riesgos)}' if riesgos
                      else 'la cuenta no tiene esos privilegios')),
        concurrencia=concurrencia or {},
    )


INTENTOS_INMUTABLES = ('sql_update', 'sql_delete', 'orm_save', 'orm_delete', 'orm_queryset_update', 'orm_queryset_delete')


def evaluar_auditoria_inmutable(respuesta, eventos_despues, concurrencia=None):
    """UPDATE y DELETE directos desde el servidor fallan y la fila queda intacta."""
    defectos = []
    datos = datos_de(respuesta) or {}
    if respuesta.get('estado_http') != 200:
        defectos.append(f'la ruta de ensayo respondió {describir(respuesta)}')
    intentos = datos.get('intentos') or {}
    for nombre in INTENTOS_INMUTABLES:
        intento = intentos.get(nombre) or {}
        if intento.get('rechazado') is not True:
            defectos.append(f'{nombre}: no se rechazó ({intento})')
        elif nombre.startswith('sql_') and (intento.get('sqlstate') != '42501' or not intento.get('disparador')):
            defectos.append(f'{nombre}: se rechazó, pero no por el disparador de inmutabilidad ({intento})')
    if not datos.get('existe') or not datos.get('intacta'):
        defectos.append(f"la fila no quedó intacta (existe={datos.get('existe')}, intacta={datos.get('intacta')})")
    if len(eventos_despues) != 1:
        defectos.append(f'{len(eventos_despues)} eventos del recurso después de los intentos (se esperaba 1)')
    return Resultado(
        clave='auditoria_inmutable', nombre='UPDATE y DELETE de auditoría lanzados desde el servidor',
        casos=['RNF-08', 'RF-19', 'API-055'], estado=PASO if not defectos else FALLO,
        esperado=('SQL UPDATE y DELETE rechazados por el disparador (SQLSTATE 42501); save, delete y '
                  'update/delete del queryset rechazados por el modelo; la fila sigue idéntica'),
        observado=(f"rechazados {sum(1 for n in INTENTOS_INMUTABLES if (intentos.get(n) or {}).get('rechazado') is True)}"
                   f"/{len(INTENTOS_INMUTABLES)}; intacta = {datos.get('intacta')}"),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_unicidad(respuestas, filas_folio, codigo='ANIMAL_FOLIO_CONFLICT', concurrencia=None):
    defectos = []
    ganan = indices_ganadores(respuestas)
    if len(ganan) != 1:
        defectos.append(f'{len(ganan)} altas confirmadas del mismo folio (se esperaba exactamente 1)')
    for indice, respuesta in enumerate(respuestas):
        if indice not in ganan and (respuesta.get('estado_http') != 409 or codigo_error(respuesta) != codigo):
            defectos.append(f'alta {indice}: {describir(respuesta)} (se esperaba 409 {codigo})')
    defectos.extend(defectos_request_id(respuestas))
    if filas_folio != 1:
        defectos.append(f'{filas_folio} filas vigentes con el folio en el rancho (se esperaba 1)')
    return Resultado(
        clave='unicidad_folio', nombre='Altas simultáneas con el mismo folio en el mismo rancho',
        casos=['RF-06', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado=f'1 alta confirmada, {len(respuestas) - 1} HTTP 409 {codigo}; 1 fila en base',
        observado=f'{resumen_estados(respuestas)}; filas en base = {filas_folio}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_folio_otro_rancho(respuesta, filas_otro_rancho, concurrencia=None):
    defectos = []
    if respuesta.get('estado_http') != 200:
        defectos.append(f'el mismo folio en el otro rancho recibió {describir(respuesta)} (se esperaba 200)')
    if filas_otro_rancho != 1:
        defectos.append(f'{filas_otro_rancho} filas del folio en el otro rancho (se esperaba 1)')
    return Resultado(
        clave='unicidad_por_rancho', nombre='El mismo folio en otro rancho es independiente',
        casos=['RF-06', 'A-03 (parte ejecutable)'], estado=PASO if not defectos else FALLO,
        esperado='HTTP 200 y 1 fila en el otro rancho: la unicidad del folio es por rancho',
        observado=f'{describir(respuesta)}; filas en el otro rancho = {filas_otro_rancho}',
        concurrencia=concurrencia or {}, defectos=defectos,
    )


# ---------------------------------------------------------------- canarios


def evaluar_canario_identidad(pares, concurrencia=None):
    mezclas = [
        (s['cuenta'], (datos_de(r) or {}).get('cuenta'))
        for s, r in pares
        if r.get('estado_http') == 200 and (datos_de(r) or {}).get('cuenta') != s['cuenta']
    ]
    detectado = bool(mezclas)
    return Resultado(
        clave='canario_identidad_global', nombre='CANARIO: identidad en variable global del módulo',
        casos=['SRS §1.3.1'], canario=True, estado=PASO if detectado else FALLO,
        esperado='El ensayo DEBE observar al menos una respuesta con la cuenta de otra petición',
        observado=(f'{len(mezclas)} mezcla(s) de cuenta en {len(pares)} peticiones '
                   f'({resumen_estados([r for _, r in pares])})'),
        concurrencia=concurrencia or {},
        defectos=[] if detectado else ['El canario no mostró su defecto: el ensayo perdió capacidad de detección entre hilos.'],
        detalle={'ejemplos': mezclas[:5]},
    )


def evaluar_canario_candado(filas_por_clave, modo, concurrencia=None):
    """filas_por_clave: {clave: (filas, [pids])}."""
    duplicadas = {c: v for c, v in filas_por_clave.items() if v[0] > 1}
    entre_procesos = {c: v for c, v in duplicadas.items() if len(set(v[1])) > 1}
    observado = (f'{len(filas_por_clave)} claves; {len(duplicadas)} con filas duplicadas; '
                 f'{len(entre_procesos)} duplicadas desde procesos distintos')
    base = dict(
        clave='canario_candado_local', nombre='CANARIO: alta única protegida solo con threading.Lock',
        casos=['SRS §1.3.1'], canario=True, concurrencia=concurrencia or {},
        detalle={'duplicadas': {c: {'filas': v[0], 'pids': sorted(set(v[1]))} for c, v in duplicadas.items()}},
    )
    if modo != MODO_GTHREAD:
        defectos = []
        if duplicadas:
            defectos.append('Con un solo proceso el candado debía serializar y aun así hubo duplicados.')
        return Resultado(
            **base, estado=NO_EJECUTADA if not duplicadas else FALLO, defectos=defectos,
            esperado='Solo se demuestra con ≥ 2 procesos (modo gthread). En un proceso el candado sí serializa.',
            observado=observado + '. Un solo proceso: el defecto no puede manifestarse en este modo.',
        )
    detectado = bool(entre_procesos)
    return Resultado(
        **base, estado=PASO if detectado else FALLO,
        esperado='El ensayo DEBE observar una clave duplicada creada desde procesos distintos',
        observado=observado,
        defectos=[] if detectado else ['El canario no mostró su defecto: el ensayo perdió capacidad de detección entre procesos.'],
    )


# ---------------------------------------------------------------- API-005: registro y verificación
#
# Las respuestas de las rutas reales de auth/ traen, además, ``encabezados`` con
# ``cache_control``, ``retry_after``, ``pid`` y ``hilo`` (estos dos los agrega el middleware de
# ensayo). Cada evaluación recibe solo respuestas y conteos ya recogidos.


def encabezado(respuesta, nombre):
    return (respuesta.get('encabezados') or {}).get(nombre)


def es_5xx(respuesta):
    estado = respuesta.get('estado_http')
    return isinstance(estado, int) and estado >= 500


def forma_error(respuesta):
    """Lo que ve el cliente de un rechazo, sin el request_id: estado, código, mensaje y detalles."""
    cuerpo = respuesta.get('cuerpo') if isinstance(respuesta.get('cuerpo'), dict) else {}
    error = cuerpo.get('error') if isinstance(cuerpo.get('error'), dict) else {}
    return repr((respuesta.get('estado_http'), error.get('code'), error.get('message'), error.get('details')))


def retry_after_valido(respuesta):
    valor = encabezado(respuesta, 'retry_after')
    return isinstance(valor, str) and valor.isdigit() and int(valor) >= 1


def defectos_rechazo_por_limite(indice, respuesta):
    defectos = []
    if respuesta.get('estado_http') != 429 or codigo_error(respuesta) != 'RATE_LIMITED':
        defectos.append(f'petición {indice}: {describir(respuesta)} (se esperaba HTTP 429 RATE_LIMITED)')
    elif not retry_after_valido(respuesta):
        defectos.append(f"petición {indice}: 429 sin Retry-After válido ({encabezado(respuesta, 'retry_after')!r})")
    return defectos


def procesos_de(respuestas):
    return sorted({encabezado(r, 'pid') for r in respuestas if encabezado(r, 'pid')})


def evaluar_registro_limite(respuestas, limite, filas, clave, nombre, casos, concurrencia=None):
    """N altas simultáneas desde un mismo origen: exactamente «limite» 201 y el resto 429."""
    defectos = []
    ganan = [i for i, r in enumerate(respuestas) if r.get('estado_http') == 201]
    if len(ganan) != limite:
        defectos.append(f'{len(ganan)} altas confirmadas desde un mismo origen (se esperaban exactamente {limite})')
    for indice, respuesta in enumerate(respuestas):
        if indice not in ganan:
            defectos.extend(defectos_rechazo_por_limite(indice, respuesta))
    ids = [(datos_de(respuestas[i]) or {}).get('id') for i in ganan]
    if len(set(ids)) != len(ids) or None in ids:
        defectos.append(f'identificadores públicos repetidos o ausentes: {ids}')
    if filas != limite:
        defectos.append(f'{filas} cuentas en base para esta ráfaga (se esperaban {limite})')
    defectos.extend(defectos_request_id(respuestas))
    return Resultado(
        clave=clave, nombre=nombre, casos=casos, estado=PASO if not defectos else FALLO,
        esperado=(f'{limite} HTTP 201 con identificadores distintos y {len(respuestas) - limite} HTTP 429 '
                  f'RATE_LIMITED con Retry-After; {limite} cuentas en base'),
        observado=f'{resumen_estados(respuestas)}; cuentas en base = {filas}; procesos {procesos_de(respuestas)}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_registro_mismo_contacto(respuestas, telefono, email, filas, concurrencia=None):
    """Altas simultáneas con el mismo teléfono y correo desde orígenes distintos."""
    defectos = []
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('estado_http') != 201:
            defectos.append(f'alta {indice}: {describir(respuesta)} (se esperaba HTTP 201)')
    datos = [datos_de(r) or {} for r in respuestas if r.get('estado_http') == 201]
    ids = [d.get('id') for d in datos]
    if len(set(ids)) != len(ids) or None in ids:
        defectos.append(f'identificadores públicos repetidos o ausentes: {ids}')
    formas = {repr(sorted((k, type(v).__name__) for k, v in d.items())) for d in datos}
    if len(formas) > 1:
        defectos.append(f'{len(formas)} formas de respuesta distintas (se esperaba 1)')
    for indice, d in enumerate(datos):
        if d.get('telefono') != telefono or d.get('email') != email:
            defectos.append(f'alta {indice}: devolvió otro contacto ({d.get("telefono")!r}, {d.get("email")!r})')
        if d.get('phone_verified') is not False or d.get('email_verified') is not False:
            defectos.append(f'alta {indice}: el contacto aparece verificado')
        if d.get('version') != 1:
            defectos.append(f'alta {indice}: versión {d.get("version")!r} (se esperaba 1, cuenta nueva)')
    textos = ' '.join(repr(r.get('cuerpo')) for r in respuestas).lower()
    for indicio in ('ya existe', 'already', 'exists', 'registrad', 'duplicad', 'en uso'):
        if indicio in textos:
            defectos.append(f'una respuesta sugiere que el contacto ya existe («{indicio}»)')
    if filas != len(respuestas):
        defectos.append(f'{filas} cuentas en base con ese correo (se esperaban {len(respuestas)})')
    defectos.extend(defectos_request_id(respuestas))
    return Resultado(
        clave='registro_mismo_contacto', nombre='Registros simultáneos con el mismo teléfono y correo desde orígenes distintos',
        casos=['RF-01', 'Regla 2.1', 'Regla 2.5'], estado=PASO if not defectos else FALLO,
        esperado=(f'{len(respuestas)} HTTP 201 con cuentas distintas y la misma forma de respuesta; ninguna dice '
                  f'que el contacto existe; {len(respuestas)} cuentas en base'),
        observado=(f'{resumen_estados(respuestas)}; identificadores distintos = {len(set(ids))}; formas = '
                   f'{len(formas)}; cuentas en base = {filas}; procesos {procesos_de(respuestas)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_solicitudes_limitadas(respuestas, aceptadas, clave, nombre, casos, esperado_extra='', concurrencia=None):
    """Solicitudes de código simultáneas: exactamente «aceptadas» 202 y el resto 429 con Retry-After."""
    defectos = []
    ganan = [i for i, r in enumerate(respuestas) if r.get('estado_http') == 202]
    if len(ganan) != aceptadas:
        defectos.append(f'{len(ganan)} desafíos creados (se esperaban exactamente {aceptadas})')
    for indice, respuesta in enumerate(respuestas):
        if indice in ganan:
            datos = datos_de(respuesta) or {}
            if set(datos) != {'challenge_id', 'status', 'expires_at'} or datos.get('status') != 'PENDING':
                defectos.append(f'petición {indice}: el desafío trae {sorted(datos)} (se esperaba challenge_id, status, expires_at)')
        else:
            defectos.extend(defectos_rechazo_por_limite(indice, respuesta))
    defectos.extend(defectos_request_id(respuestas))
    return Resultado(
        clave=clave, nombre=nombre, casos=casos, estado=PASO if not defectos else FALLO,
        esperado=(f'{aceptadas} HTTP 202 sin código ni destinatario y {len(respuestas) - aceptadas} HTTP 429 '
                  f'RATE_LIMITED con Retry-After' + (f'; {esperado_extra}' if esperado_extra else '')),
        observado=f'{resumen_estados(respuestas)}; procesos {procesos_de(respuestas)}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_confirmacion_simultanea(respuestas, antes, despues, campo_verificado, accion_auditoria, concurrencia=None):
    """M confirmaciones simultáneas del mismo desafío con el código correcto.

    ``antes`` y ``despues``: estado de la cuenta ({'version', campo_verificado, 'auditoria'}).
    """
    defectos = []
    ganan = [i for i, r in enumerate(respuestas) if r.get('estado_http') == 200]
    if len(ganan) != 1:
        defectos.append(f'{len(ganan)} confirmaciones aceptadas del mismo desafío (se esperaba exactamente 1)')
    rechazos = [r for i, r in enumerate(respuestas) if i not in ganan]
    for indice, respuesta in enumerate(respuestas):
        if indice not in ganan and (respuesta.get('estado_http') != 400 or codigo_error(respuesta) != 'VALIDATION_ERROR'):
            defectos.append(f'confirmación {indice}: {describir(respuesta)} (se esperaba 200 o 400 VALIDATION_ERROR)')
    if len({forma_error(r) for r in rechazos}) > 1:
        defectos.append('los rechazos no tienen la misma respuesta')
    if despues.get(campo_verificado) is not True:
        defectos.append(f'{campo_verificado} = {despues.get(campo_verificado)!r} después de confirmar')
    if despues.get('version') != (antes.get('version') or 0) + 1:
        defectos.append(f"versión {antes.get('version')} → {despues.get('version')} (se esperaba subir exactamente 1)")
    auditorias = (despues.get('auditoria') or {}).get(accion_auditoria, 0) - (antes.get('auditoria') or {}).get(accion_auditoria, 0)
    if auditorias != 1:
        defectos.append(f'{auditorias} registros de auditoría {accion_auditoria} (se esperaba 1)')
    defectos.extend(defectos_request_id(respuestas))
    return Resultado(
        clave='confirmacion_simultanea', nombre='Confirmaciones simultáneas del mismo desafío con el código correcto',
        casos=['RF-01', 'Regla 2.5', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado=(f'1 HTTP 200 y {len(respuestas) - 1} HTTP 400 VALIDATION_ERROR idénticos; contacto verificado una '
                  f'vez: versión +1 y 1 auditoría {accion_auditoria}'),
        observado=(f"{resumen_estados(respuestas)}; versión {antes.get('version')} → {despues.get('version')}; "
                   f'{campo_verificado} = {despues.get(campo_verificado)}; auditorías {accion_auditoria} = {auditorias}; '
                   f'procesos {procesos_de(respuestas)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_tope_intentos(incorrectas, correcta_despues, desafio, cuenta, campo_verificado, maximo=5, concurrencia=None):
    """Muchas confirmaciones simultáneas con código incorrecto y después el correcto."""
    defectos = []
    todas = [*incorrectas, correcta_despues]
    for indice, respuesta in enumerate(todas):
        if respuesta.get('estado_http') != 400 or codigo_error(respuesta) != 'VALIDATION_ERROR':
            etiqueta = 'el código correcto tras el tope' if indice == len(incorrectas) else f'intento {indice}'
            defectos.append(f'{etiqueta}: {describir(respuesta)} (se esperaba HTTP 400 VALIDATION_ERROR)')
    if len({forma_error(r) for r in todas}) > 1:
        defectos.append('los rechazos no tienen la misma respuesta (el código correcto tras el tope se distingue)')
    intentos = (desafio or {}).get('attempts')
    if not isinstance(intentos, int) or intentos > maximo:
        defectos.append(f'{intentos!r} intentos registrados (máximo {maximo})')
    elif intentos != maximo:
        defectos.append(f'{intentos} intentos registrados tras {len(incorrectas)} fallidos (se esperaban {maximo})')
    if (desafio or {}).get('status') != 'LOCKED':
        defectos.append(f"estado del desafío {(desafio or {}).get('status')!r} (se esperaba LOCKED)")
    if cuenta.get(campo_verificado) is not False:
        defectos.append(f'{campo_verificado} = {cuenta.get(campo_verificado)!r} tras el tope')
    defectos.extend(defectos_request_id(todas))
    return Resultado(
        clave='tope_intentos', nombre='Tope de 5 intentos con confirmaciones incorrectas simultáneas',
        casos=['Regla 2.5', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado=(f'{len(incorrectas)} HTTP 400 idénticos; después el código correcto también 400 con la misma '
                  f'respuesta; {maximo} intentos registrados, desafío LOCKED, contacto sin verificar'),
        observado=(f'incorrectas: {resumen_estados(incorrectas)}; correcta después: {describir(correcta_despues)}; '
                   f"intentos = {intentos}; estado = {(desafio or {}).get('status')}; "
                   f'{campo_verificado} = {cuenta.get(campo_verificado)}; procesos {procesos_de(incorrectas)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_contacto_en_disputa(respuestas_por_cuenta, finales, campo_verificado, accion_verificacion,
                                accion_retencion, concurrencia=None):
    """Dos cuentas con desafío vigente para el mismo contacto confirman a la vez.

    La primera lo deja verificado y lo conserva; la confirmación ordinaria de la
    otra no se lo quita: gasta su código y recibe un 409 genérico.

    ``respuestas_por_cuenta``: {cuenta: [respuestas]}; ``finales``: {cuenta: estado en base}.
    """
    defectos = []
    todas = [r for lista in respuestas_por_cuenta.values() for r in lista]
    for respuesta in todas:
        if es_5xx(respuesta) or respuesta.get('error'):
            defectos.append(f'respuesta {describir(respuesta)} (ninguna debía fallar en el servidor)')
    aceptadas, retenidas = {}, {}
    for cuenta, lista in respuestas_por_cuenta.items():
        aceptadas[cuenta] = sum(1 for r in lista if r.get('estado_http') == 200)
        retenidas[cuenta] = sum(1 for r in lista if r.get('estado_http') == 409)
        for respuesta in lista:
            estado = respuesta.get('estado_http')
            if estado not in (200, 400, 409):
                defectos.append(f'{cuenta}: {describir(respuesta)} (se esperaba 200, 400 o 409)')
            elif estado == 409 and (codigo_error(respuesta) != 'STATE_CONFLICT' or detalles_error(respuesta)):
                defectos.append(f'{cuenta}: {describir(respuesta)} con detalles {detalles_error(respuesta)!r} '
                                '(se esperaba STATE_CONFLICT sin detalles)')
    con_200 = [c for c, n in aceptadas.items() if n]
    con_409 = [c for c, n in retenidas.items() if n]
    if sum(aceptadas.values()) != 1:
        defectos.append(f'{sum(aceptadas.values())} confirmaciones aceptadas {aceptadas} (se esperaba exactamente 1)')
    if sum(retenidas.values()) != 1:
        defectos.append(f'{sum(retenidas.values())} confirmaciones con 409 {retenidas} '
                        '(se esperaba exactamente 1: el código de la otra cuenta se gasta una vez)')
    if set(con_200) & set(con_409):
        defectos.append(f'{sorted(set(con_200) & set(con_409))}: la misma cuenta recibió 200 y 409')
    verificadas = [c for c, estado in finales.items() if estado.get(campo_verificado) is True]
    if len(verificadas) != 1:
        defectos.append(f'{len(verificadas)} cuentas con el contacto verificado al final (se esperaba exactamente 1)')
    elif verificadas != con_200:
        defectos.append(f'verificada al final {verificadas}, pero la 200 fue de {con_200} (la primera debía conservarlo)')
    for cuenta, estado in finales.items():
        auditoria = estado.get('auditoria') or {}
        es_titular = cuenta in verificadas
        esperado = {accion_verificacion: 1 if es_titular else 0, accion_retencion: 0 if es_titular else 1}
        observado = {accion: auditoria.get(accion, 0) for accion in esperado}
        if observado != esperado:
            defectos.append(f'{cuenta}: auditoría {observado} (se esperaba {esperado})')
        ajenas = sorted(a for a in auditoria if a not in esperado and a != 'CREATE')
        if ajenas:
            defectos.append(f'{cuenta}: auditorías inesperadas {ajenas} (a ninguna cuenta se le retira el contacto)')
        version_esperada = 2 if es_titular else 1
        if estado.get('version') != version_esperada:
            defectos.append(f"{cuenta}: version = {estado.get('version')} (se esperaba {version_esperada})")
    defectos.extend(defectos_request_id(todas))
    return Resultado(
        clave='contacto_en_disputa', nombre='Mismo teléfono: dos cuentas confirman a la vez y la primera lo conserva',
        casos=['RF-01', 'Regla 2.5', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado=('Ninguna respuesta 5xx; exactamente una 200 y exactamente una 409 STATE_CONFLICT sin detalles, de '
                  'cuentas distintas; el resto 400; al final solo la cuenta de la 200 tiene el contacto verificado '
                  f'(versión 2, 1 auditoría {accion_verificacion}); la otra queda sin cambios, con 1 auditoría '
                  f'{accion_retencion}'),
        observado=(f'{resumen_estados(todas)}; 200 de {con_200}; 409 de {con_409}; verificada al final: {verificadas}; '
                   f'procesos {procesos_de(todas)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_auth_transversal(respuestas, concurrencia=None):
    """Todas las respuestas de auth/ del bloque: sin 5xx, no-store, request_id y Retry-After en 429."""
    defectos = []
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('error'):
            defectos.append(f'petición {indice}: {describir(respuesta)}')
            continue
        if es_5xx(respuesta):
            defectos.append(f'petición {indice}: {describir(respuesta)} (5xx)')
        if encabezado(respuesta, 'cache_control') != 'no-store':
            defectos.append(f"petición {indice}: Cache-Control = {encabezado(respuesta, 'cache_control')!r}")
        if respuesta.get('estado_http') == 429 and not retry_after_valido(respuesta):
            defectos.append(f'petición {indice}: 429 sin Retry-After válido')
    defectos.extend(defectos_request_id(respuestas))
    cinco = sum(1 for r in respuestas if es_5xx(r))
    return Resultado(
        clave='auth_transversal', nombre='Respuestas de auth/ en todo el bloque API-005',
        casos=['RF-01', 'ADR-004', 'DOC-002 §1.6'], estado=PASO if not defectos else FALLO,
        esperado=('Ninguna 5xx ni error de transporte; todas con Cache-Control: no-store; X-Request-ID = '
                  'meta.request_id sin repetidos; todo 429 con Retry-After'),
        observado=f'{len(respuestas)} respuestas ({resumen_estados(respuestas)}); 5xx = {cinco}; {len(defectos)} defecto(s)',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_reparto_auth(rafagas, modo, minimo=2, concurrencia=None):
    """rafagas: {nombre: [pids que atendieron]}. En gthread cada ráfaga debe tocar ≥ 2 procesos."""
    observado = '; '.join(f'{nombre}: {len(set(pids))} proceso(s)' for nombre, pids in rafagas.items()) or 'sin ráfagas'
    base = dict(
        clave='auth_reparto', nombre='Reparto de las ráfagas de auth/ entre procesos', casos=['SRS §1.3.1'],
        concurrencia=concurrencia or {}, detalle={n: sorted(set(p)) for n, p in rafagas.items()},
    )
    if modo != MODO_GTHREAD:
        return Resultado(
            **base, estado=NO_EJECUTADA,
            esperado=f'Cada ráfaga atendida por ≥ {minimo} procesos (solo en modo gthread)',
            observado=observado + '. Un solo proceso: no acredita el reparto entre procesos.',
        )
    cortas = [nombre for nombre, pids in rafagas.items() if len(set(pids)) < minimo]
    return Resultado(
        **base, estado=PASO if rafagas and not cortas else FALLO,
        esperado=f'Cada ráfaga atendida por ≥ {minimo} procesos: los límites se ejercieron entre procesos',
        observado=observado,
        defectos=[f'la ráfaga «{n}» no se repartió entre procesos: no demuestra el límite entre procesos' for n in cortas]
        or ([] if rafagas else ['no hubo ráfagas que evaluar']),
    )


# ---------------------------------------------------------------- API-013 afiliación


def _acciones(eventos):
    return [e.get('action') for e in eventos]


def evaluar_aprobaciones_simultaneas(por_rancho, concurrencia=None):
    """(a) Dos aprobaciones simultáneas de afiliaciones distintas del mismo rancho.

    ``por_rancho``: lista de {'rancho', 'respuestas': [2 respuestas], 'afiliaciones': filas de
    /api/ensayo/conteos/?afiliaciones_rancho=…}. Por rancho se espera 1×200 y 1×409
    STATE_CONFLICT, una sola afiliación ACTIVE, la otra REJECTED con su alta CANCELLED por el
    sistema y los eventos exactos de cada recurso.
    """
    defectos, todas = [], []
    for caso in por_rancho:
        rancho, respuestas, filas = caso['rancho'], caso['respuestas'], caso['afiliaciones']
        todas.extend(respuestas)
        estados = sorted((r.get('estado_http') or 0) for r in respuestas)
        if estados != [200, 409]:
            defectos.append(f'rancho {rancho}: {resumen_estados(respuestas)} (se esperaba 1× HTTP 200 y 1× HTTP 409)')
        for respuesta in respuestas:
            if respuesta.get('estado_http') == 409 and codigo_error(respuesta) != 'STATE_CONFLICT':
                defectos.append(f'rancho {rancho}: 409 con {codigo_error(respuesta)} (se esperaba STATE_CONFLICT)')
        activas = [f for f in filas if f.get('status') == 'ACTIVE']
        if len(activas) != 1 or len(filas) != 2:
            defectos.append(f'rancho {rancho}: {len(activas)} afiliaciones ACTIVE de {len(filas)} (se esperaba 1 de 2)')
            continue
        ganadora = activas[0]
        perdedora = next(f for f in filas if f is not ganadora)
        if perdedora.get('status') != 'REJECTED':
            defectos.append(f"rancho {rancho}: la otra afiliación quedó {perdedora.get('status')} (se esperaba REJECTED)")
        alta_perdedora = (perdedora.get('solicitudes') or [{}])[0]
        if (alta_perdedora.get('status'), alta_perdedora.get('resolved_by_rule')) != (
                'CANCELLED', 'afiliacion_aprobada_en_otra_asociacion'):
            defectos.append(f'rancho {rancho}: la alta perdedora quedó {alta_perdedora.get("status")} '
                            f'por {alta_perdedora.get("resolved_by_rule")!r} (se esperaba CANCELLED por el sistema)')
        esperados = (
            ('afiliación ganadora', ganadora.get('eventos', []), ['CREATE', 'RESOLVE']),
            ('alta ganadora', (ganadora.get('solicitudes') or [{}])[0].get('eventos', []), ['CREATE', 'RESOLVE']),
            ('afiliación perdedora', perdedora.get('eventos', []), ['CREATE', 'CANCEL']),
            ('alta perdedora', alta_perdedora.get('eventos', []), ['CREATE', 'CANCEL']),
        )
        for nombre, eventos, acciones in esperados:
            if _acciones(eventos) != acciones:
                defectos.append(f'rancho {rancho}: eventos de la {nombre} = {_acciones(eventos)} (se esperaba {acciones})')
        cancelaciones = [e for e in perdedora.get('eventos', []) if e.get('action') == 'CANCEL']
        if any(e.get('actor_type') != 'SYSTEM' for e in cancelaciones):
            defectos.append(f'rancho {rancho}: la cancelación de la perdedora no la registró el sistema')
    if any(es_5xx(r) or r.get('error') for r in todas):
        defectos.append('hubo respuestas 5xx o errores de transporte')
    defectos.extend(defectos_request_id(todas))
    return Resultado(
        clave='api013_aprobacion_simultanea',
        nombre='Aprobaciones simultáneas de dos afiliaciones del mismo rancho (dos asociaciones)',
        casos=['RF-02', 'REGLAS 2.4', 'MODELO_DE_DATOS «Afiliación»', 'API-013'],
        estado=PASO if not defectos else FALLO,
        esperado='Por rancho: 1× HTTP 200 y 1× HTTP 409 STATE_CONFLICT; 1 afiliación ACTIVE, la otra REJECTED con su '
                 'alta CANCELLED por el sistema; eventos CREATE+RESOLVE de la ganadora y CREATE+CANCEL de la perdedora',
        observado=f'{len(por_rancho)} ranchos; {resumen_estados(todas)}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_salida_simultanea(vencidas, vigente, respuestas_vencidas, respuesta_vigente, comandos,
                              concurrencia=None):
    """(b) Confirmación de baja simultánea con varias ejecuciones del comando de vencimiento.

    ``vencidas``: filas (una afiliación por rancho) cuyo plazo ya venció; ``vigente``: fila de la
    baja aún en plazo; ``respuestas_vencidas``: confirmaciones enviadas a las vencidas mientras
    corrían los comandos; ``comandos``: [{'codigo', 'terminadas'}]. Cada vencida debe terminar
    una sola vez, por el sistema, con ``ended_at`` igual a la fecha límite, un solo evento CLOSE y
    un solo expediente; las confirmaciones de vencidas, 409 STATE_CONFLICT; la vigente, 200.
    """
    defectos = []
    for fila in vencidas:
        prefijo = f"afiliación {fila.get('id')}"
        if fila.get('status') != 'ENDED':
            defectos.append(f"{prefijo}: quedó {fila.get('status')} (se esperaba ENDED)")
        if fila.get('ended_at') != fila.get('withdrawal_due_at'):
            defectos.append(f"{prefijo}: ended_at={fila.get('ended_at')} distinto de la fecha límite {fila.get('withdrawal_due_at')}")
        cierres = [e for e in fila.get('eventos', []) if e.get('action') == 'CLOSE']
        if len(cierres) != 1:
            defectos.append(f'{prefijo}: {len(cierres)} eventos CLOSE (se esperaba 1)')
        elif (cierres[0].get('actor_type'), cierres[0].get('system_rule')) != ('SYSTEM', 'vencimiento_baja_afiliacion'):
            defectos.append(f'{prefijo}: el cierre no fue del sistema por vencimiento')
        if fila.get('archivos') != 1 or fila.get('archivo_snapshot_at') != fila.get('ended_at'):
            defectos.append(f"{prefijo}: {fila.get('archivos')} expedientes, instantánea {fila.get('archivo_snapshot_at')} "
                            '(se esperaba 1 con snapshot_at = ended_at)')
        if _acciones(fila.get('eventos_archivo', [])) != ['CREATE']:
            defectos.append(f"{prefijo}: eventos del expediente = {_acciones(fila.get('eventos_archivo', []))}")
        baja = next((s for s in fila.get('solicitudes', []) if s.get('kind') == 'WITHDRAWAL'), {})
        if baja.get('status') != 'APPROVED' or _acciones(baja.get('eventos', [])) != ['RESOLVE']:
            defectos.append(f"{prefijo}: la baja quedó {baja.get('status')} con eventos {_acciones(baja.get('eventos', []))}")
    for indice, respuesta in enumerate(respuestas_vencidas):
        if respuesta.get('estado_http') != 409 or codigo_error(respuesta) != 'STATE_CONFLICT':
            defectos.append(f'confirmación {indice} de una vencida: {describir(respuesta)} (se esperaba 409 STATE_CONFLICT)')
    if respuesta_vigente.get('estado_http') != 200:
        defectos.append(f'confirmación de la baja vigente: {describir(respuesta_vigente)} (se esperaba 200)')
    cierres_vigente = [e for e in vigente.get('eventos', []) if e.get('action') == 'CLOSE']
    if vigente.get('status') != 'ENDED' or len(cierres_vigente) != 1 or cierres_vigente[0].get('actor_type') != 'USER':
        defectos.append(f"baja vigente: {vigente.get('status')} con {len(cierres_vigente)} cierres "
                        '(se esperaba ENDED con 1 cierre de la administradora)')
    if vigente.get('archivos') != 1:
        defectos.append(f"baja vigente: {vigente.get('archivos')} expedientes (se esperaba 1)")
    for indice, comando in enumerate(comandos):
        if comando.get('codigo') != 0 or comando.get('terminadas') is None:
            defectos.append(f"comando {indice}: código {comando.get('codigo')}, salida no reconocida")
    por_comando = sum(c.get('terminadas') or 0 for c in comandos)
    if por_comando > len(vencidas):
        defectos.append(f'los comandos informan {por_comando} terminaciones para {len(vencidas)} bajas vencidas')
    todas = [*respuestas_vencidas, respuesta_vigente]
    defectos.extend(defectos_request_id(todas))
    return Resultado(
        clave='api013_salida_simultanea',
        nombre='Confirmación de baja simultánea con el comando de vencimiento (varias ejecuciones)',
        casos=['RF-02', 'REGLAS 2.4', 'REGLAS 7.1', 'A-03/A-23 desafiliación y archivo', 'API-013'],
        estado=PASO if not defectos else FALLO,
        esperado='Cada baja vencida: ENDED una sola vez con ended_at = fecha límite, 1 CLOSE del sistema, 1 expediente; '
                 'confirmaciones de vencidas 409 STATE_CONFLICT; la vigente 200; comandos con código 0',
        observado=(f'{len(vencidas)} vencidas terminadas: {por_comando} por los comandos y '
                   f'{len(vencidas) - por_comando} al tratarlas por la API; {resumen_estados(respuestas_vencidas)} en '
                   f'confirmaciones de vencidas; vigente {describir(respuesta_vigente)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


# ---------------------------------------------------------------- pendientes y salida


# ---------------------------------------------------------------- API-021: parto por la ruta del producto

INSTANTE_UTC = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$')
CAMPOS_ACUSE = {'operation_id', 'status', 'received_at', 'resource_id', 'resource_version'}


def acuse_de(respuesta):
    cuerpo = respuesta.get('cuerpo')
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get('meta'), dict):
        return cuerpo['meta'].get('receipt')
    return None


def defectos_mismo_resultado(respuestas, estado):
    """Todas con el mismo estado HTTP, el mismo `data` y el mismo acuse; `request_id` propio."""
    defectos = []
    for indice, respuesta in enumerate(respuestas):
        if respuesta.get('error') or respuesta.get('estado_http') != estado:
            defectos.append(f'envío {indice}: {describir(respuesta)} (se esperaba HTTP {estado})')
    correctas = [r for r in respuestas if r.get('estado_http') == estado]
    for nombre, lectura in (('resultados', datos_de), ('acuses', acuse_de)):
        distintos = {json.dumps(lectura(r), sort_keys=True) for r in correctas}
        if len(distintos) > 1:
            defectos.append(f'{len(distintos)} {nombre} distintos para la misma operación (se esperaba 1)')
    defectos.extend(defectos_request_id(respuestas))
    return defectos


def defectos_acuse(acuse, operation_id, estados, recurso, version):
    if not isinstance(acuse, dict):
        return ['la respuesta no trae meta.receipt']
    defectos = []
    if set(acuse) != CAMPOS_ACUSE:
        defectos.append(f'el acuse trae los campos {sorted(acuse)}')
    if acuse.get('operation_id') != operation_id:
        defectos.append(f'el acuse es de la operación {acuse.get("operation_id")}, no de {operation_id}')
    if acuse.get('status') not in estados:
        defectos.append(f'estado del acuse {acuse.get("status")!r}; se esperaba {" o ".join(estados)}')
    if not isinstance(acuse.get('received_at'), str) or not INSTANTE_UTC.match(acuse['received_at']):
        defectos.append(f'received_at no es un instante UTC con Z: {acuse.get("received_at")!r}')
    if recurso is None or (acuse.get('resource_id'), acuse.get('resource_version')) != (recurso, version):
        defectos.append(f'el acuse apunta a {acuse.get("resource_id")} v{acuse.get("resource_version")}; '
                        f'el resultado es {recurso} v{version}')
    return defectos


def evaluar_parto_producto(rondas, conteos, esperados_conteos, operation_id, crias_esperadas=2, concurrencia=None):
    todas = [r for ronda in rondas for r in ronda]
    defectos = defectos_mismo_resultado(todas, 201)
    primera = next((r for r in todas if r.get('estado_http') == 201), {})
    parto, acuse = datos_de(primera) or {}, acuse_de(primera)
    crias, mapa = parto.get('crias') or [], parto.get('client_refs') or []
    if (parto.get('nacidos_vivos'), parto.get('mortinatos')) != (crias_esperadas, 0):
        defectos.append(f'conteos del parto: {parto.get("nacidos_vivos")} vivos y {parto.get("mortinatos")} mortinatos; '
                        f'se esperaban {crias_esperadas} y 0')
    identidades = [c.get('id') for c in crias]
    if len(set(identidades)) != crias_esperadas or [m.get('animal_id') for m in mapa] != identidades:
        defectos.append(f'{len(crias)} crías y {len(mapa)} client_refs; se esperaban {crias_esperadas} identidades '
                        'distintas y el mismo orden en ambos')
    defectos.extend(defectos_acuse(acuse, operation_id, ('EVIDENCE_PENDING',), parto.get('id'), parto.get('version')))
    defectos.extend(defectos_conteos(conteos, esperados_conteos, 'conteo en base'))
    return Resultado(
        clave='api021_reintentos', nombre='API-021: parto de dos crías por la ruta del producto, con reserva, reenviado',
        casos=['A-06', 'RF-06', 'RNF-07', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado=(f'{len(todas)} respuestas HTTP 201 con el mismo Parto y el mismo acuse EVIDENCE_PENDING; 1 parto, '
                  f'{crias_esperadas} crías, 1 operación, 1 evento de auditoría y la reserva consumida una vez'),
        observado=(f'{resumen_estados(todas)}; parto {parto.get("id")} v{parto.get("version")}, acuse '
                   f'{(acuse or {}).get("status")}; conteos {conteos}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
        detalle={'procesos': procesos_de(todas)},
    )


def evaluar_parto_producto_otro_contenido(conflictos, conteos_antes, conteos_despues, primera, reenvio, concurrencia=None):
    defectos = defectos_todos_con_error(conflictos, 409, 'IDEMPOTENCY_CONFLICT')
    defectos.extend(f'envío {i}: un conflicto no lleva acuse' for i, r in enumerate(conflictos) if acuse_de(r) is not None)
    if conteos_antes != conteos_despues:
        defectos.append(f'cambiaron filas: antes {conteos_antes}, después {conteos_despues}')
    if (reenvio.get('estado_http') != 201 or datos_de(primera) is None or datos_de(reenvio) != datos_de(primera)
            or acuse_de(reenvio) != acuse_de(primera)):
        defectos.append(f'el reenvío del contenido original ya no devuelve el primer resultado: {describir(reenvio)}')
    return Resultado(
        clave='api021_otro_contenido', nombre='API-021: misma operación con otro contenido por la ruta del producto',
        casos=['A-06', 'ADR-005'], estado=PASO if not defectos else FALLO,
        esperado=('Todas HTTP 409 IDEMPOTENCY_CONFLICT sin acuse ni filas nuevas; el contenido original sigue '
                  'devolviendo el primer resultado'),
        observado=(f'{resumen_estados(conflictos)}; totales sin cambio = {conteos_antes == conteos_despues}; '
                   f'reenvío del original: {describir(reenvio)}'),
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_parto_producto_rollback(respuestas, conteos_antes, conteos_despues, conteos_operacion, concurrencia=None):
    defectos = defectos_todos_con_error(respuestas, 404, 'NOT_FOUND')
    # Límite actual declarado frente a ADR-005: el rechazo revierte la operación, así que un
    # acuse en esta respuesta no correspondería a nada guardado.
    defectos.extend(f'envío {i}: trae acuse, pero el rechazo no deja operación guardada'
                    for i, r in enumerate(respuestas) if acuse_de(r) is not None)
    if conteos_antes != conteos_despues:
        defectos.append(f'quedaron filas de un parto rechazado: antes {conteos_antes}, después {conteos_despues}')
    defectos.extend(defectos_conteos(
        conteos_operacion, {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0, 'revisiones_madre': 0},
        'parto rechazado'))
    return Resultado(
        clave='api021_rollback', nombre='API-021: segunda cría inválida a media transacción por la ruta del producto',
        casos=['A-06', 'RF-06', 'RNF-07'], estado=PASO if not defectos else FALLO,
        esperado='Todas HTTP 404 NOT_FOUND; cero filas nuevas (ni parto, ni primera cría, ni operación)',
        observado=f'{resumen_estados(respuestas)}; totales sin cambio = {conteos_antes == conteos_despues}; {conteos_operacion}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def evaluar_parto_producto_duplicado(pares, conteos, concurrencia=None):
    """`pares` son (operation_id, respuesta) de capturas distintas del mismo parto, enviadas a la vez."""
    respuestas = [r for _, r in pares]
    defectos = defectos_request_id(respuestas)
    confirmadas = [o for o, r in pares if r.get('estado_http') == 201]
    for operacion, respuesta in pares:
        datos, acuse = datos_de(respuesta) or {}, acuse_de(respuesta)
        if respuesta.get('estado_http') == 201:
            defectos.extend(defectos_acuse(acuse, operacion, ('EVIDENCE_PENDING',), datos.get('id'), datos.get('version')))
        elif respuesta.get('estado_http') == 202:
            if datos.get('status') != 'UNDER_REVIEW' or 'crias' in datos:
                defectos.append(f'operación {operacion}: una revisión no declara animales ni otro estado ({datos})')
            defectos.extend(defectos_acuse(acuse, operacion, ('UNDER_REVIEW',), datos.get('id'), datos.get('version')))
        else:
            defectos.append(f'operación {operacion}: {describir(respuesta)} (se esperaba HTTP 201 o 202)')
    if len(confirmadas) != 1:
        defectos.append(f'{len(confirmadas)} capturas confirmadas (HTTP 201); se esperaba exactamente 1')
    defectos.extend(defectos_conteos(conteos, {
        'partos_madre': 1, 'crias_madre': 1, 'revisiones_madre': len(pares) - 1, 'nuevas_animales': 1,
        'nuevas_operaciones': len(pares),
    }, 'conteo en base'))
    return Resultado(
        clave='api021_duplicado', nombre='API-021: capturas distintas del mismo parto enviadas a la vez',
        casos=['RF-06', 'RNF-07', 'ADR-005', 'Regla 3.5'], estado=PASO if not defectos else FALLO,
        esperado=(f'Exactamente 1 HTTP 201 y {len(pares) - 1} HTTP 202 UNDER_REVIEW con su acuse; 1 parto y 1 cría: '
                  'las capturas en revisión no agregan animales'),
        observado=f'{resumen_estados(respuestas)}; conteos {conteos}',
        concurrencia=concurrencia or {}, defectos=defectos[:50],
    )


def pendiente(clave, nombre, casos, motivo):
    return Resultado(
        clave=clave, nombre=nombre, casos=casos, estado=PENDIENTE,
        esperado='No ejecutable con el código actual', observado=motivo,
    )


def codigo_salida(resultados):
    """0 si todo lo ejecutado pasó y los canarios fallaron como debían; 1 en otro caso."""
    return 1 if any(r.estado == FALLO for r in resultados) else 0
