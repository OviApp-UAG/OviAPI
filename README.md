# OviAPI

API compartida de **OviApp**, proyecto académico de la UAG para gestionar ranchos ovinos. Este componente concentrará las reglas de negocio y el acceso a los datos utilizados por la aplicación móvil y la web.

## Estado actual

Repositorio en preparación. Actualmente contiene documentación inicial; todavía no incluye una API ejecutable, contratos de endpoints, dependencias ni pruebas automatizadas.

La tecnología de la API está **por definir**. La elección de Django para OviWeb no determina automáticamente la implementación de este componente.

## Responsabilidades previstas

- Aplicar permisos por usuario, rancho y afiliación de la asociación.
- Gestionar la información de animales, parentesco, nacimientos y eventos incluidos en el alcance.
- Aplicar los bloqueos y solicitudes de corrección definidos para nacimientos.
- Atender la sincronización de capturas móviles, evitando duplicaciones por reintentos.
- Proporcionar los datos necesarios para dietas e indicadores conforme a las reglas documentadas.
- Coordinar el acceso a la base de datos y al almacenamiento de imágenes.

Estas responsabilidades orientan el diseño; la lista final de funciones del prototipo sigue pendiente de aprobación.

## Relación con los demás componentes

[OviMobile](https://github.com/OviApp-UAG/OviMobile) y [OviWeb](https://github.com/OviApp-UAG/OviWeb) consumirán esta API mediante HTTPS. Las reglas y los permisos comunes deben aplicarse aquí, además de las validaciones de cada interfaz.

La arquitectura prevista separa la base de datos del almacenamiento de imágenes. El motor, los servicios de AWS y el alojamiento concreto aún no están definidos.

## Antes de implementar

Consulta la guía y los requerimientos en [OviDocs](https://github.com/OviApp-UAG/OviDocs). Entre las decisiones pendientes están:

- Contratos de operaciones, validaciones y respuestas de error.
- Alta de cuentas, autenticación y permisos detallados.
- Orden temporal de conflictos y revocación de acceso sin conexión.
- Reserva de nacimientos y sincronización al cerrar el mes.
- Fórmulas de indicadores y referencias nutricionales validadas.

Los requisitos originales y sus identificadores se conservan en OviDocs.

## Desarrollo y colaboración

Todavía no hay instrucciones de instalación o ejecución: se incorporarán cuando exista una implementación y se definan sus dependencias.

Trabaja en una rama para cada cambio, relaciona el trabajo con sus requisitos y presenta un pull request con el propósito y la validación realizada. Usa datos de prueba y conserva la trazabilidad de las decisiones de negocio.

## Repositorios del proyecto

| Repositorio | Responsabilidad | Tecnología indicada |
| --- | --- | --- |
| [OviDocs](https://github.com/OviApp-UAG/OviDocs) | Contexto, requisitos, modelos y decisiones del proyecto | Markdown y fuentes documentales |
| [OviAPI](https://github.com/OviApp-UAG/OviAPI) | Reglas de negocio, permisos y acceso compartido a los datos | Por definir |
| [OviWeb](https://github.com/OviApp-UAG/OviWeb) | Interfaz web de la asociación ganadera | Django, con comportamiento de PWA previsto |
| [OviMobile](https://github.com/OviApp-UAG/OviMobile) | Captura y consulta desde el dispositivo del productor o encargado | Flutter |
