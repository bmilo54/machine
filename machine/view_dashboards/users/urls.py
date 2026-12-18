from django.urls import path

from view_dashboards.users.views import (
    UserProfileCreateView,
    UserProfileDeleteView,
    UserProfileListView,
    UserProfilePasswordView,
    UserProfileUpdateView,
)

urlpatterns = [
    path(r"users/", UserProfileListView.as_view(), name="user_profile_list"),
    path(r"users/create/", UserProfileCreateView.as_view(), name="user_profile_create"),
    path(r"users/<int:pk>/edit/", UserProfileUpdateView.as_view(), name="user_profile_update"),
    path(r"users/<int:pk>/password/", UserProfilePasswordView.as_view(), name="user_profile_password"),
    path(r"users/<int:pk>/delete/", UserProfileDeleteView.as_view(), name="user_profile_delete"),
]
