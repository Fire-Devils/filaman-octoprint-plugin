# coding=utf-8
from conftest import make_plugin


def test_update_information(tmp_path):
    p = make_plugin(tmp_path)
    p._plugin_version = "1.2.3"
    info = p.get_update_information()
    assert list(info) == ["filaman"]
    assert info["filaman"] == {
        "displayName": "FilaMan",
        "displayVersion": "1.2.3",
        "type": "github_release",
        "user": "Fire-Devils",
        "repo": "filaman-octoprint-plugin",
        "current": "1.2.3",
        "pip": "https://github.com/Fire-Devils/filaman-octoprint-plugin/archive/{target_version}.zip",
    }


def test_update_hook_registered(tmp_path):
    import octoprint_filaman as mod

    mod.__plugin_load__()
    hook = mod.__plugin_hooks__["octoprint.plugin.softwareupdate.check_config"]
    assert hook == mod.__plugin_implementation__.get_update_information
