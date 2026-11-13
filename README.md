# OviAPI

API compartida de **OviApp**, proyecto académico de la UAG para gestionar ranchos ovinos. Este componente concentrará las reglas de negocio y el acceso a los datos utilizados por la aplicación móvil y la web.

## Estado actual

Repositorio en preparación. Actualmente contiene documentación inicial; todavía no incluye una API ejecutable, contratos de endpoints, dependencias ni pruebas automatizadas.

El backend está definido con **Python + Django REST Framework**. La API REST se comunica sobre **HTTPS**, centraliza la autenticación y aplica **RBAC + permisos por rancho**. Utilizará **PostgreSQL** y **Amazon S3** en AWS.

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

La API y **PostgreSQL** se alojarán en una misma **Amazon EC2 con Linux**, en contenedores separados gestionados mediante **Docker Compose**. La API utilizará **Gunicorn**; PostgreSQL tendrá conexión interna privada, sin acceso público, y un volumen persistente. Las fotos y evidencias se conservarán en **Amazon S3**, separado de EC2. El dimensionamiento, la configuración HTTPS/TLS, los respaldos y la operación siguen pendientes; no hay un despliegue realizado.

## Antes de implementar

Consulta la guía y los requerimientos en [OviDocs](https://github.com/OviApp-UAG/OviDocs). Entre las decisiones pendientes están:

- Contratos de operaciones, validaciones y respuestas de error.
- Alta de cuentas, mecanismo de sesión o tokens de la autenticación centralizada y permisos detallados por operación.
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
| [OviAPI](https://github.com/OviApp-UAG/OviAPI) | Reglas de negocio, permisos y acceso compartido a los datos | Python + Django REST Framework |
| [OviWeb](https://github.com/OviApp-UAG/OviWeb) | Interfaz web de la asociación ganadera | React + TypeScript + Vite |
| [OviMobile](https://github.com/OviApp-UAG/OviMobile) | Captura y consulta desde el dispositivo del productor o encargado | Flutter + Dart; SQLite local |
