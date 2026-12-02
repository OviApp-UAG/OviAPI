# ADR de API-042 · Dictamen profesional y perfiles combinados

**Estado** · Decisión de ingeniería para `testing`, 2 de diciembre de 2026. G-02 se acredita por cada revisión profesional real. Esta decisión cubre nutrición. Los protocolos clínicos restantes de DOC-006 se revisan en sus propios flujos.

## Contexto y evidencia

El SRS §6.3, RF-09 y A-19 distinguen cálculo, borrador y aprobación profesional. DOC-002 §1.6.8 exige evidencia para aprobar un perfil y, para aprobar una fórmula, también exige la evaluación de su versión exacta. DOC-003 conserva revisiones de ingredientes, perfiles, fórmulas y sus asignaciones. OviAPI ya implementaba estos cálculos, borradores y asignaciones. Faltaban la evidencia privada de nutrición, la transición de aprobación y la aplicabilidad de perfiles con condiciones simultáneas. [API-042](https://github.com/OviApp-UAG/OviAPI/issues/51) · [DOC-006](https://github.com/OviApp-UAG/OviDocs/issues/28) · [DOC-002](https://github.com/OviApp-UAG/OviDocs/blob/main/arquitectura/CONTRATOS_API.md) · [DOC-003](https://github.com/OviApp-UAG/OviDocs/blob/main/arquitectura/MODELO_DE_DATOS.md)

| Fuente | Hallazgo y aplicación | Límite |
| --- | --- | --- |
| National Research Council, *Nutrient Requirements of Small Ruminants* (2007). [DOI](https://doi.org/10.17226/11654) | Síntesis de referencia que distingue etapas y efectos de edad, raza, ambiente y función fisiológica. El perfil debe explicitar el ámbito revisado. | La revisión es de 2007. Aplicar sus modelos a un animal exige entradas e interpretación profesional. |
| Freer, Dove y Nolan, *Nutrient Requirements of Domesticated Ruminants* (2007). [CSIRO Publishing](https://www.publishing.csiro.au/book/5688/) | Referencia técnica para nutrición de rumiantes y contexto de pastoreo. Refuerza la necesidad de considerar forraje, disponibilidad y selección del alimento. | Se consultó la descripción editorial. El marco australiano y la descripción por sí solos no sustentan un cálculo para un rancho mexicano. |
| INRAE, *Le système d’alimentation INRA 2018 pour les ruminants. 1. Bases conceptuelles* (2026). [DOI](https://doi.org/10.20870/productions-animales.2026.39.2.9526) | Los autores describen interacciones entre consumo, digestibilidad, características de alimentos y respuesta animal. El cálculo aritmético de una mezcla es solo una parte del juicio profesional. | Se consultó el resumen indexado y el informe institucional. El alcance del modelo es mayor que el contrato de OviAPI. [Informe INRAE](https://www.inrae.fr/sites/default/files/pdf/Rapport_ARA_web_vf.pdf#page=18) |
| Pesántez-Pacheco y cols., *Maternal Metabolic Demands Caused by Pregnancy and Lactation* (2019). [Estudio primario](https://pmc.ncbi.nlm.nih.gov/articles/PMC6617180/) | Se observó gestación concurrente con lactancia en ovejas lecheras Lacaune. El trabajo documenta demandas concurrentes y limitaciones de consumo. | Raza, manejo y objetivos específicos. La extrapolación a animales de carne, otras razas o etapas requiere criterio profesional. |
| Shelby Filley, *Nutrient requirements of sheep*, Oregon State University Extension (2019, revisado en 2024). [Tabla 1](https://extension.oregonstate.edu/catalog/nutrient-requirements-sheep) | Coinciden los valores orientativos del 26 de noviembre con las filas de 110 lb de la tabla de ovejas adultas. El empadre corresponde a un período concreto de suplementación, y la fila citada para gestación avanzada corresponde a las últimas cuatro semanas en un escenario de tasa de parición alta. | Es una adaptación de NRC 1985 y presenta escenarios separados, con cantidades expresadas en materia seca. Su peso y etapa no definen una ración universal. |
| Daniela Vanesa Martínez Suárez, *Evaluación de cuatro dosis de somatotrofina sobre el crecimiento en corderos de raza Columbia* (UNAM, 2013). [Tesis, §5.3](https://tesiunamdocumentos.dgb.unam.mx/ptd2013/enero/0687943/0687943.pdf#page=28) | La metodología coincide con la mezcla de suplemento aportada el 26 de noviembre. Se ofreció a libre acceso a corderos antes del destete en un sistema particular. | Es el contexto alimentario de un estudio, no una ración completa ni una prueba comparativa de seguridad o eficacia nutricional de esa mezcla para otros sistemas. |
| SEP, Registro Nacional de Profesionistas (consulta vigente). [Portal oficial](https://cedulaprofesional.sep.gob.mx/) · [Comunicado SEP](https://www.gob.mx/sep/prensa/boletin-311-presenta-sep-nuevo-portal-del-registro-nacional-de-profesionistas-y-la-emision-de-cedulas-en-68-lenguas-indigenas-del-pais) | Permite cotejar la credencial cuando corresponde. OviAPI reutiliza una acreditación verificada por un responsable y el permiso individual de nutrición del rancho para representar competencia y designación. | El registro de título o profesión no acredita la revisión de un perfil. La autorización SENASICA se refiere a actividades específicas de la legislación aplicable. [LFSA](https://www.diputados.gob.mx/LeyesBiblio/pdf/LFSA.pdf) |

La investigación aportada en conversación del 26 de noviembre presenta valores orientativos y un ejemplo de suplemento para corderos. La búsqueda local solo encontró su referencia resumida. Las coincidencias en Oregon State y UNAM permiten contrastar los contextos de los ejemplos y conservarlos como referencias para borradores. Peso, consumo, condición corporal, etapa de gestación o lactancia, crecimiento, número de crías y objetivo pueden importar en una revisión. Por ejemplo, el crecimiento juvenil puede coincidir con gestación o lactancia. Las etapas administrativas de OviAPI identifican contexto de edad o manejo. La ganancia efectiva, la producción de leche, la condición corporal y el número de fetos requieren datos independientes.

## 1. Dictamen profesional y evidencia

| Alternativa | Evaluación |
| --- | --- |
| Nota o URL libre | Fácil de operar, con integridad y acceso inciertos. Puede identificar documentación de referencia en el informe. Es insuficiente como único respaldo del dictamen. |
| Acción autenticada con informe privado asociado a la versión | Suficiente para identificar la decisión humana, el alcance, la versión y los bytes. Reutiliza permisos, acuses y almacenamiento. Requiere una carga por versión. **Elegida**. |
| Certificación externa y firma digital obligatoria | Mayor costo, operación e integración. El SRS pide un dictamen trazable, con verificación de competencia por los responsables del producto. |

El actor debe contar con `nutrition.validate`, sección y vínculo efectivos en el rancho, y acreditación profesional vigente verificada por otra persona. La verificación de identidad y competencia corresponde al responsable designado. El permiso es por rancho y la API lo revalida al guardar. Para un MVZ se coteja la cédula cuando corresponde. La decisión interna de OviApp no equivale a una actuación oficial de SENASICA. La API restringe la evidencia a personal profesional autorizado y el historial general evita exponer referencias privadas de la acreditación. [Ley de protección de datos](https://www.diputados.gob.mx/LeyesBiblio/pdf/LFPDPPP.pdf)

El catálogo vigente concede esta acción al perfil `PRIVATE_VET` cuando su vínculo incluye el permiso. El alta y la verificación de acreditaciones se gestionan mediante el mecanismo operativo de backend existente. OviAPI no da de alta acreditaciones por una declaración del usuario ni consulta SEP automáticamente.

El profesional prepara un PDF que identifique la versión, las fuentes y supuestos, el alcance, las restricciones, la vigencia y las observaciones. Para un **perfil** revisa población y criterios, límites, unidades, bases y fuentes. Para una **fórmula** revisa además las versiones y análisis de ingredientes, proporciones, cantidad prevista, suficiencia del consumo, restricciones y evaluación contra el perfil aprobado. Cuando necesite observaciones que el backend no registra, debe consignarlas en el informe y resolver la aplicabilidad profesionalmente. La detección de formato, huellas, permisos, límites y consistencia es técnica. La adecuación nutricional es una decisión humana que queda atribuida a la cuenta que ejecuta la aprobación.

## 2. Versiones, vigencia y revocación

La revisión es única por fila de versión. Conserva actor, acreditación, motivo, fecha, evaluación de fórmula cuando corresponde, vínculos de evidencia y huellas del contenido revisado y de los PDF almacenados. El contrato público conserva la identidad lógica y `base_version` designa la revisión exacta. Cada cambio crea otra versión en borrador. Esa regla incluye cambios descriptivos y evita clasificar de forma ambigua qué información se revisó. La protección de base cubre contenido, composición y evidencia del dictamen. La API serializa aprobación, revocación y asignación bajo el bloqueo de rancho, con acuse idempotente y restricciones de unicidad.

| Transición | Regla |
| --- | --- |
| Crear o revisar → `DRAFT` | El autor usa las facultades vigentes de creación. Una revisión nueva conserva la identidad lógica y parte con su propia vigencia y contenido. |
| `DRAFT` → `VALIDATED` | Actuación profesional explícita con evidencia. Una fórmula exige una evaluación directa de su composición y un perfil con un dictamen efectivo. El sistema comprueba nuevamente la composición y las restricciones. |
| `VALIDATED` → `REVOKED` | Profesional habilitado registra motivo. Se conserva el dictamen y evidencia anteriores. Una nueva aprobación requiere otra versión. |

Sin una decisión favorable, una versión sigue en borrador. La API evita duplicar el trámite general de solicitudes con estados intermedios de revisión. `INACTIVE` sigue siendo una clasificación de consulta. El vencimiento se aplica por fecha. Publicar otra versión no cambia una asignación existente. El registro legado con metadatos de validación conserva su comportamiento previo con `review_status: LEGACY`. Los dictámenes registrados con este mecanismo usan `RECORDED`. Una aprobación legada sin informe vinculado no acredita G-02 ni puede respaldar una nueva aprobación de fórmula.

Las consultas existentes conservan `DRAFT`, `VALIDATED` e `INACTIVE` en `status`. Después de una revocación informan `INACTIVE` junto con `decision_status: REVOKED`. El dictamen y la acción de revocación distinguen `REVOKED` directamente. Los clientes que solo reconocen los estados previos pueden seguir leyendo sus catálogos.

## 3. Condiciones simultáneas

| Alternativa | Evaluación |
| --- | --- |
| Perfil separado por cada combinación | Seguro si cada uno tiene dictamen, pero crece el catálogo por combinaciones y deja poco margen para otros criterios. |
| Composición calculada de requerimientos | Podría aplicarse con un modelo profesional validado y las entradas necesarias. Sumar perfiles completos puede duplicar mantenimiento e ignorar consumo e interacciones. Se descarta para este alcance. |
| Perfil versionado con criterios multidimensionales | Describe varias condiciones en una sola versión, sin catálogo combinatorio ni prescripción derivada. Permite aprobación, comparación y trazabilidad. **Elegida**. |
| Híbrido con un motor adicional | El modelo de criterios permite extenderse si en otro alcance se valida un motor profesional, sus entradas y límites. Mantener ese motor hoy agregaría complejidad y responsabilidad clínica. |

Se mantiene `situacion_fisiologica` para compatibilidad y se agrega `criterios` con valores de catálogo por sexo, gestación, lactancia y sanidad. Especie y categoría siguen en el perfil. El rango de peso es opcional, pero cuando figura exige una medición real compatible. Las condiciones simultáneas utilizan dimensiones independientes. `CONFIRMED` y `NURSING` pueden coexistir en una hembra. Un perfil que exige una sola de esas condiciones no autoriza la combinación. Los datos adicionales que aún no tienen proyección fiable quedan para evaluación profesional. El catálogo de esta entrega evita inventar límites biológicos o inferir actividad productiva a partir de un estado administrativo.

En sanidad se compara la proyección de hechos de aislamiento y reintegración. `NO_ALERT` expresa que esa proyección no tiene una alerta, y los tratamientos no se equiparan con ese resultado. En lactancia se requiere aclarar la situación gestacional cuando falta un diagnóstico. La reevaluación por peso es una alerta derivada de la última medición aplicable y del rango aprobado. No modifica la historia de pesajes o asignaciones.

## 4. Aplicabilidad y selección

La asignación recibe una fórmula y versión explícitas. El backend comprueba estancia, ranchos, autorizaciones, vigencias, peso y criterios del perfil aprobado, incluido el alcance combinado. Solo cuenta la información disponible a la fecha evaluada. Entre identidades de perfil distintas, la comparación usa dimensiones y rangos explícitos. Si varias revisiones de una identidad están vigentes, la versión que refiere la fórmula determina cuál se aplica. La falta de una coincidencia inequívoca, un perfil parcial o un dato indispensable devuelve un conflicto que requiere revisión. No se prioriza por fecha ni identificador. Un dictamen nuevo de fórmula respalda la cantidad revisada de esa versión. Para cambiarla se crea y revisa la versión correspondiente.

## 5. Reevaluación y operación

Se conserva la asignación anterior con su fórmula, perfil, cantidad y período. Un cambio de las condiciones revisadas, un peso fuera del rango aplicable, un evento clínico o una revocación puede marcarla `PENDING_REEVALUATION`. El sistema no sustituye dietas automáticamente. Las asignaciones nuevas requieren ambas versiones habilitadas y se procesan en línea.

- Cargar con `POST /api/v1/files/`, multipart de ADR-006. Usar `resource_id` igual a `version_resource_id` de la fila revisada y propósito `NUTRITION_PROFILE_REVIEW` o `NUTRITION_FORMULA_REVIEW`. El servidor valida el PDF y sus hashes. La descarga autorizada usa el enlace privado existente.
- Aprobar mediante las rutas `validate/` de DOC-002 con `operation_id`, `base_version`, `motivo` y `evidence_ids`. La fórmula también requiere `evaluation_id` y `evaluation_version`.
- Evaluar la fórmula base con las versiones precisas. La evaluación guarda la huella de sus insumos. Una evaluación previa sin huella se puede volver a ejecutar. `fecha_aplicacion` permite comprobar un borrador para el día en que se planea usarlo dentro de la vigencia.
- Consultar el dictamen profesional en `versions/{revision}/review/` y revocar la revisión exacta mediante `revoke/` con `operation_id`, `base_version` y `motivo`. Crear otra revisión de perfil mediante `nutrition-profiles/{identity}/versions/`, siguiendo el patrón existente de fórmulas.

La API conserva los endpoints existentes y agrega campos y operaciones. La versión consultada de OviMobile todavía envía una lista vacía de informes. Consumir el flujo nuevo desde esa pantalla requiere integrar la carga de evidencia del contrato descrito arriba. La infraestructura de evidencia se ejercitó con almacenamiento de prueba. Para una aprobación efectiva quedan el profesional designado, su verificación y el informe específico del rancho, y la configuración operativa del almacenamiento privado.

## Validaciones

Las migraciones `0034_nutrition_professional_review` y `0035_protect_nutrition_reviews` se aplicaron, se revirtieron a `0033` y volvieron a aplicarse en PostgreSQL 17.6 de QA. La reversión se comprobó antes de cargar dictámenes y archivos nutricionales. El esquema previo carece de un destino para dicha evidencia. La detección de cambios de modelos y `git diff --check` quedaron limpios.

Pasaron 157 pruebas focalizadas de nutrición, almacenamiento, contratos integrados y auditoría. Incluyeron dictamen de perfil combinado, evaluación y aprobación de fórmula, asignación, revisión exacta del PDF, rechazo por datos o alcance insuficientes, revocación, reintentos, aprobación simultánea y la carrera entre asignación y revocación. Los datos sintéticos de los ensayos existen exclusivamente en la base de pruebas.

La suite completa ejecutó 1,323 pruebas en PostgreSQL 17.6 con `OVIAPI_RUN_POSTGRES_VERSION_TESTS=1` y terminó con código de salida 0, sin fallos, errores ni omisiones.
