from django.urls import path
from . import views, views_panel

urlpatterns = [
    # Internal Dashboard
    path("", views.dashboard, name="dashboard"),
    path("tickets/", views.ticket_list, name="ticket_list"),
    path("inventario/", views.inventory_list, name="inventory_list"),
    path("inventario/agregar/", views.inventory_add, name="inventory_add"),
    path("inventario/<int:pk>/", views.inventory_detail, name="inventory_detail"),
    path("inventario/<int:pk>/editar/", views.inventory_edit, name="inventory_edit"),
    path("inventario/<int:pk>/eliminar/", views.inventory_delete, name="inventory_delete"),
    path("tickets/export/excel/", views.ticket_export_excel, name="ticket_export_excel"),
    path("tickets/export/cobro/", views.ticket_export_billing_pdf, name="ticket_export_billing_pdf"),
    path("tickets/acciones/", views.ticket_bulk, name="ticket_bulk"),
    path("tickets/tablero/", views_panel.ticket_board, name="ticket_board"),
    path("tickets/<str:token>/mover/", views_panel.ticket_move, name="ticket_move"),
    path("buscar/", views_panel.quick_search, name="quick_search"),
    path("cobros/", views_panel.cobros_list, name="cobros_list"),
    path("cobros/emitir/", views_panel.cobro_new, name="cobro_new"),
    path("cobros/emitir/vista-previa/", views_panel.cobro_preview_pdf, name="cobro_preview_pdf"),
    path("cobros/<int:pk>/", views_panel.cobro_detail, name="cobro_detail"),
    path("cobros/<int:pk>/pdf/", views_panel.cobro_pdf, name="cobro_pdf"),
    path("cobros/<int:pk>/accion/", views_panel.cobro_action, name="cobro_action"),
    path("empresas/", views_panel.company_list, name="company_list"),
    path("configuracion/", views_panel.app_settings, name="app_settings"),
    path("tickets/<str:token>/", views.ticket_detail, name="ticket_detail"),
    path("tickets/<str:token>/pdf/", views.ticket_pdf, name="ticket_pdf"),
    path("tickets/<str:token>/image/", views.ticket_image, name="ticket_image"),

    # Public Portal
    path("portal/<slug:company_slug>/", views.portal_home, name="portal_home"),
    path("portal/<slug:company_slug>/login/", views.portal_login, name="portal_login"),
    path("portal/<slug:company_slug>/logout/", views.portal_logout, name="portal_logout"),
    path("portal/<slug:company_slug>/inventario/", views.portal_inventory, name="portal_inventory"),
    path("portal/<slug:company_slug>/ticket/<str:token>/", views.portal_ticket, name="portal_ticket"),
    path("portal/<slug:company_slug>/ticket/<str:token>/pdf/", views.portal_ticket_pdf, name="portal_ticket_pdf"),
    path("portal/<slug:company_slug>/ticket/<str:token>/image/", views.portal_ticket_image, name="portal_ticket_image"),
]
