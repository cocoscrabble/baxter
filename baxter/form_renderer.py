"""The project's form renderer: the one place a Django form's layout lives.

``{{ form }}`` renders ``components/form.html`` and ``{{ form.x.as_field_group }}``
renders ``components/form_field.html``, both through the project's TEMPLATES
(hence ``TemplatesSetting``, and ``django.forms`` in INSTALLED_APPS for the
widget templates). See templates/components/README.md.
"""

from django.forms.renderers import TemplatesSetting


class BaxterFormRenderer(TemplatesSetting):
    form_template_name = "components/form.html"
    field_template_name = "components/form_field.html"
