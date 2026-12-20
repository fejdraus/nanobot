from typing import Any

from nanobot.channels.gitlab_review.descriptors import stale_descriptors

PAGE = "Pkg/BanzaAMFreedom/Schemas/TsiContractSection_FormPage"
DATA = "Pkg/Banza.AM.Integration/Data/BnzIntegrMapping_BnzASPStatToken"
DATE_DIFF = '@@ -4 +4 @@\n-    "ModifiedOnUtc": "\\/Date(1793339951000)\\/",\n+    "ModifiedOnUtc": "\\/Date(1796000000000)\\/",'


def _change(path: str, diff: str = "@@ -1 +1 @@\n-a\n+b", **flags: Any) -> dict[str, Any]:
    return {"new_path": path, "old_path": path, "diff": diff, **flags}


def test_changed_element_without_its_descriptor_is_stale() -> None:
    changes = [_change(f"{PAGE}/metadata.json"), _change(f"{DATA}/data.json"), _change(f"{DATA}/descriptor.json", DATE_DIFF)]

    assert stale_descriptors(changes) == [f"{PAGE}/descriptor.json"]


def test_descriptor_changed_without_the_date_is_stale() -> None:
    caption = '@@ -6 +6 @@\n-    "Caption": "Old"\n+    "Caption": "New"'

    assert stale_descriptors([_change(f"{PAGE}/metadata.json"), _change(f"{PAGE}/descriptor.json", caption)]) == [
        f"{PAGE}/descriptor.json"
    ]


def test_new_element_and_unreadable_descriptor_diff_are_not_judged() -> None:
    other = "Pkg/BanzaAMFreedom/Schemas/TsiTempContractSection_FormPage_handlers"
    changes = [
        _change(f"{other}/metadata.json", new_file=True),
        _change(f"{other}/descriptor.json", new_file=True),
        _change(f"{PAGE}/metadata.json"),
        _change(f"{PAGE}/descriptor.json", ""),
    ]

    assert stale_descriptors(changes) == []


def test_files_outside_package_elements_are_ignored() -> None:
    changes = [_change("Pkg/AMLead/Resources/LeadPage.ClientUnit/resource.ru-RU.xml"), _change("README.md")]

    assert stale_descriptors(changes) == []


def test_packages_in_the_root_of_the_repository_are_checked() -> None:
    changes = [{"new_path": "TsiMegaCRM/Schemas/Page/Page.js", "diff": "+x"}]
    assert stale_descriptors(changes) == ["TsiMegaCRM/Schemas/Page/descriptor.json"]
