from mergewise.adapters.memory.files import MemoryDir
from mergewise.application.ports.memory import MemoryFiles


def test_read_update_and_confinement(tmp_path):
    m = MemoryDir(tmp_path)
    assert isinstance(m, MemoryFiles)
    assert m.read("lessons/gl-1/acme-api.md") == ""
    m.update("lessons/gl-1/acme-api.md", lambda text: text + "# acme/api\n")
    m.update("lessons/gl-1/acme-api.md", lambda text: text + "- one\n")
    assert m.read("lessons/gl-1/acme-api.md") == "# acme/api\n- one\n"
    for bad in ("../escape.md", "/etc/passwd", "lessons/../../x.md"):
        try:
            m.read(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
