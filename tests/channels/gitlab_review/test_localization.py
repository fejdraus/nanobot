from typing import Any

from nanobot.channels.gitlab_review.localization import localization_faults

PAGE = "Pkg/BanzaAMFreedom/Resources/BnzEcpAddSignerPathMiniCard.ClientUnit"


def _resource(culture: str, *items: tuple[str, str], new: bool = True) -> dict[str, Any]:
    lines = "\n".join(f'+\t\t\t<Item Name="{name}" Value="{value}" />' for name, value in items)
    return {"new_path": f"{PAGE}/resource.{culture}.xml", "diff": f"@@ -0,0 +1 @@\n{lines}", "new_file": new}


def _faults(*changes: dict[str, Any]) -> list[str]:
    return [fault.render().removeprefix(f"{PAGE}/") for fault in localization_faults(changes)]


def test_wrong_schema_titles_are_found() -> None:
    faults = _faults(
        _resource("ru-RU", ("Caption", "Мини карточка добавления пути подписанта")),
        _resource("en-US", ("Caption", "Мини карточка")),
        _resource("kk-KZ", ("Caption", "Новая модальная страница")),
    )

    assert faults == [
        'resource.en-US.xml: "Мини карточка" — Cyrillic text in en-US',
        'resource.kk-KZ.xml: "Новая модальная страница" — default name the wizard gives a new schema',
    ]


def test_kazakh_title_copied_from_english_is_found() -> None:
    faults = _faults(_resource("en-US", ("Caption", "ORD form page")), _resource("kk-KZ", ("Caption", "ORD form page")))

    assert faults == ['resource.kk-KZ.xml: "ORD form page" — same text as in en-US']


def test_strings_other_than_the_title_and_proper_titles_are_not_judged() -> None:
    faults = _faults(
        _resource("en-US", ("Caption", "Signer path mini card"), ("LocalizableStrings.Save.Value", "Сохранить")),
        _resource("kk-KZ", ("Caption", "BnzAtc_FormPage_handlers")),
        _resource("ru-RU", ("Caption", "BnzAtc_FormPage_handlers")),
    )

    assert faults == []


def test_unchanged_title_is_not_judged() -> None:
    diff = '@@ -5 +5 @@\n \t\t\t<Item Name="Caption" Value="Мини карточка" />\n-\t\t\t<Item Name="A" Value="a" />\n+\t\t\t<Item Name="A" Value="b" />'

    assert _faults({"new_path": f"{PAGE}/resource.en-US.xml", "diff": diff}) == []


def test_resources_in_the_root_of_the_repository_are_checked() -> None:
    path = "TsiMegaCRM/Resources/Page.ClientUnit/resource.en-US.xml"
    faults = localization_faults([{"new_path": path, "diff": '+<Item Name="Caption" Value="Страница" />'}])
    assert [fault.path for fault in faults] == [path]
