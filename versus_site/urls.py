"""
URL configuration for versus_site project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from versus_site.update.views import update_application_view, update_ready_view

# Explicit subset of django.contrib.auth.urls: password reset is deliberately
# omitted because the app has no mail service. Password change renders the
# registration templates shipped with django.contrib.admin.
urlpatterns = [
    # Public update readiness probe; the only path exempt from the write gate.
    path('_update/ready', update_ready_view, name='versus-update-ready'),
    # Superuser-only release update page; listed before the admin catch-all.
    path('admin/update/', update_application_view, name='versus-update'),
    path('admin/', admin.site.urls),
    path('accounts/login/', auth_views.LoginView.as_view(), name='login'),
    path('accounts/logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('accounts/password_change/', auth_views.PasswordChangeView.as_view(), name='password_change'),
    path('accounts/password_change/done/', auth_views.PasswordChangeDoneView.as_view(), name='password_change_done'),
    path('', include('library.urls')),
]
