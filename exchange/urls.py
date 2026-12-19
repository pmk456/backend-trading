from django.urls import path

from . import views

urlpatterns = [
    path('market/', views.market, name='market'),
    path('stocks/<str:symbol>/', views.stock, name='stock'),
    path('stocks/<str:symbol>/candles/', views.candles, name='candles'),

    path('compare/', views.compare, name='compare'),
    path('compare/days/', views.compare_days, name='compare-days'),
    path('compare/snapshot/', views.compare_snapshot, name='compare-snapshot'),

    path('orders/', views.orders, name='orders'),
    path('orders/preview/', views.order_preview, name='order-preview'),
    path('orders/<str:order_id>/', views.order, name='order'),

    path('accounts/', views.accounts, name='accounts'),
    path('accounts/<str:account_id>/', views.account, name='account'),
    path('accounts/<str:account_id>/trades/', views.account_trades, name='account-trades'),

    path('admin/clock/', views.admin_clock, name='admin-clock'),
    path('admin/event/', views.admin_event, name='admin-event'),
    path('admin/reset/', views.admin_reset, name='admin-reset'),
    path('admin/system/', views.admin_system, name='admin-system'),
]
