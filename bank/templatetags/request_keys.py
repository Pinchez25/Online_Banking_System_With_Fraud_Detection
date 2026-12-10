from django import template

from bank.forms import RequestKeyForm

register = template.Library()


@register.simple_tag
def request_key_field():
    return RequestKeyForm(auto_id=False)["request_key"]
