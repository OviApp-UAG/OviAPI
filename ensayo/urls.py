from django.urls import path

from . import canarios, views

app_name = 'ensayo'
urlpatterns = [
    path('identidad/', views.IdentidadView.as_view(), name='identidad'),
    path('partos/', views.PartoView.as_view(), name='partos'),
    path('animales/<uuid:pk>/', views.AnimalView.as_view(), name='animal'),
    path('conteos/', views.ConteosView.as_view(), name='conteos'),
    path('configuracion/', views.ConfiguracionView.as_view(), name='configuracion'),
    path('verificacion/', views.VerificacionEnsayoView.as_view(), name='verificacion'),
    path('auditoria/inmutable/', views.AuditoriaInmutableView.as_view(), name='auditoria-inmutable'),
    # CANARIOS: defectos sembrados a propósito (ver ensayo/canarios.py).
    path('canario/identidad-global/', canarios.CanarioIdentidadGlobalView.as_view(), name='canario-identidad-global'),
    path('canario/alta-unica/', canarios.CanarioAltaUnicaView.as_view(), name='canario-alta-unica'),
]
