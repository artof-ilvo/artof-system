from django.urls import path
from . import views
from .agent import views as agent

app_name = 'system'

urlpatterns = [
    path('', views.settings, name='settings'),
    path('settings/', views.settings, name='settings'),
    path('settings/edit', views.edit_settings, name='edit_settings'),
    path('settings/restart', views.restart_system, name='restart_system'),
    path('process/', views.processes, name='process'),
    path('process/start', views.start_process, name='start_process'),
    path('process/stop', views.stop_process, name='stop_process'),
    path('process/edit', views.edit_process, name='edit_process'),
    path('addon/', views.addons, name='addon'),
    path('addon/start', views.start_addon, name='start_addon'),
    path('addon/stop', views.stop_addon, name='stop_addon'),
    path('addon/update', views.update_addon, name='update_addon'),
    path('addon/edit', views.edit_addon, name='edit_addon'),
    path('addon/delete', views.delete_addon, name='delete_addon'),
    path('monitor/', views.monitor, name='monitor'),
    path('monitor/edit', views.monitor_edit, name='monitor_edit'),
    path('monitor/pulse', views.monitor_pulse, name='monitor_pulse'),
    path('implement/', views.implement, name='implement'),
    path('implement/edit', views.implement_edit, name='implement_edit'),
    path('implement/remove', views.implement_remove, name='implement_remove'),
    path('agent/', agent.page, name='agent'),
    path('agent/state', agent.state, name='agent_state'),
    path('agent/safety', agent.safety_state, name='agent_safety'),
    path('agent/configure', agent.configure, name='agent_configure'),
    path('agent/token', agent.token, name='agent_token'),
    path('agent/approve', agent.approve, name='agent_approve'),
    path('agent/reject', agent.reject, name='agent_reject'),
    path('agent/select', agent.select, name='agent_select'),
    path('agent/undo', agent.undo, name='agent_undo'),
    path('agent/test', agent.test, name='agent_test')
]
