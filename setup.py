# coding=utf-8
import setuptools

plugin_identifier = "filaman"
plugin_package = "octoprint_filaman"
plugin_name = "OctoPrint-FilaMan"
plugin_version = "0.1.0"
plugin_description = (
    "Pick the filament spool per tool from your FilaMan server and book the "
    "filament used by each print."
)
plugin_author = "Fire-Devils"
plugin_author_email = ""
plugin_url = "https://github.com/Fire-Devils/filaman-octoprint-plugin"
plugin_license = "AGPL-3.0-or-later"
plugin_requires = ["requests"]
plugin_additional_data = []
plugin_additional_packages = []
plugin_ignored_packages = []
additional_setup_parameters = {"python_requires": ">=3.9,<4"}

try:
    import octoprint_setuptools
except ImportError:
    print(
        "Could not import OctoPrint's setuptools, are you sure you are running that under "
        "the same python installation that OctoPrint is installed under?"
    )
    import sys

    sys.exit(-1)

setup_parameters = octoprint_setuptools.create_plugin_setup_parameters(
    identifier=plugin_identifier,
    package=plugin_package,
    name=plugin_name,
    version=plugin_version,
    description=plugin_description,
    author=plugin_author,
    mail=plugin_author_email,
    url=plugin_url,
    license=plugin_license,
    requires=plugin_requires,
    additional_packages=plugin_additional_packages,
    ignored_packages=plugin_ignored_packages,
    additional_data=plugin_additional_data,
)

if len(additional_setup_parameters):
    from octoprint.util import dict_merge

    setup_parameters = dict_merge(setup_parameters, additional_setup_parameters)

setuptools.setup(**setup_parameters)
