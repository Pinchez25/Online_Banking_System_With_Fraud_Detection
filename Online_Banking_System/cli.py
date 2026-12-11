"""The `bank_manage` command: Django's management utility for this project."""
import sys

from django.core.management import execute_from_command_line


def main() -> None:
    execute_from_command_line(sys.argv)
