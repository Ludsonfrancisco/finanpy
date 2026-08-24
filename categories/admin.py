from django.contrib import admin

from .models import Category, CategoryRule


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'user', 'type', 'color', 'created_at')
    list_filter = ('type', 'user', 'created_at')
    search_fields = ('name', 'user__email')
    ordering = ('user', 'name')


@admin.register(CategoryRule)
class CategoryRuleAdmin(admin.ModelAdmin):
    list_display = ('pattern', 'category', 'household', 'updated_at')
    list_filter = ('category__type', 'household')
    search_fields = ('pattern', 'category__name')
    ordering = ('pattern',)
