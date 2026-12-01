"""
Admin-triggered NAS update: code shared by the Django app and the host helper.

Everything in this package must stay pure standard library (no Django, no
third-party imports) because the root-owned host helper imports it outside
the application image.
"""
