"""What another program keeps in a hidden folder of the bundle's root is no part of the bundle."""
from okfy.bundle import Bundle, hidden


def test_a_hidden_folder_has_no_concepts(tmp_path):
    for name in ["notes/a.md", ".kept/notes/a.md", ".kept/protocols/memory.md", ".note.md"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("---\ntype: note\ntitle: A\n---\nText.\n" if "notes/" in name else "no fields\n")
    bundle = Bundle(tmp_path)
    assert [c.id for c in bundle.concepts()] == ["notes/a"]
    assert bundle.folders() == {"notes"}
    assert hidden(".kept") and not hidden("notes")
