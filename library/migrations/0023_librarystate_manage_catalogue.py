from django.db import migrations


class Migration(migrations.Migration):
    """Adds the editor permission. The "Library Editors" group is created on
    post_migrate (library.permissions.ensure_editors_group), after permissions exist."""

    dependencies = [
        ('library', '0022_allmusic'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='librarystate',
            options={'permissions': [('manage_catalogue', 'Can manage the shared music catalogue')]},
        ),
    ]
