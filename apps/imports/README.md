# Importación DOC-005

La simulación valida procedencia de una emisión y el permiso vigente del importador; este puede ser distinto del exportador original. `POST ranches/{id}/imports/template/` entrega una plantilla personalizada. La entrada opcional `animal_ids` precarga fichas permitidas y guarda sus versiones base en el contexto del servidor, que ninguna celda puede reemplazar.

Confirmar requiere `operation_id`, `base_version`, `simulation_version` y `unit_ids`. El acuse se conserva para repetir una confirmación con los mismos datos. Una identidad externa ya aplicada con otro contenido pasa a revisión, en lugar de descartarse como duplicado idéntico.

Las unidades de parto incorporan sus fichas y pesos de nacimiento y utilizan `BirthInput` y `births.submit`; una camada inválida no deja crías independientes. Las camadas mixtas requieren revisión porque DOC-005 no identifica cuál cría es mortinata. Los adaptadores sanitarios y financieros usan sus servicios de dominio; cierres, permisos y versiones continúan siendo obligatorios.

Las actualizaciones de ficha requieren la versión de emisión, permiso de edición directa y que no exista protección institucional del nacimiento. Cambiar folio, identificadores o filiación se remite a sus trámites, sin sobrescribir historia. Una referencia financiera de contraparte sin datos suficientes no se inventa.

El archivo original expira a 30 días; `purge_import_files` retira los binarios vencidos conservando el informe auditable. Programar el comando corresponde a operación. No se ejecutaron pruebas ni migraciones durante esta revisión.
