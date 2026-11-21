"""Decisión «pasó / falló / no ejecutada / pendiente» del ensayo de concurrencia.

Sin dependencias de Django ni de red: recibe respuestas ya recogidas por el conductor
(``tools/ensayo_concurrencia.py``) y devuelve ``Resultado``. Así la lógica que decide se
prueba con datos sembrados (``ensayo/tests.py``).

Una respuesta normalizada es un dict con ``estado_http`` (int o None), ``x_request_id``
(str o None), ``cuerpo`` (dict o None) y ``error`` (texto de transporte o None).
"""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field

PASO = 'PASÓ'
FALLO = 'FALLÓ'
NO_EJECUTADA = 'NO EJECUTADA EN ESTE MODO'
PENDIENTE = 'PENDIENTE'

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


# ---------------------------------------------------------------- pendientes y salida


def pendiente(clave, nombre, casos, motivo):
    return Resultado(
        clave=clave, nombre=nombre, casos=casos, estado=PENDIENTE,
        esperado='No ejecutable con el código actual', observado=motivo,
    )


def codigo_salida(resultados):
    """0 si todo lo ejecutado pasó y los canarios fallaron como debían; 1 en otro caso."""
    return 1 if any(r.estado == FALLO for r in resultados) else 0
