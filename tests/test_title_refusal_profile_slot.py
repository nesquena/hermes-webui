"""The memo key's owning-profile slot keeps its partitions (#9245).

The default profile owns a slot of its own, and an unresolved owning profile
owns a DIFFERENT one.  Collapsing them would let a decision recorded under a
borrowed profile home change the default profile's title request.
"""

import pytest

from api import streaming

pytestmark = pytest.mark.skipif(
    not hasattr(streaming, "_title_refusal_profile_slot"),
    reason="the owning-profile memo slot does not exist on the frozen master baseline",
)


def _slot(profile_home):
    return streaming._title_refusal_profile_slot(profile_home)


def test_default_profile_and_unresolved_owner_are_distinct_slots():
    from api.profiles import get_hermes_home_for_profile

    default_slot = _slot(str(get_hermes_home_for_profile("default")))
    unresolved_slot = _slot(None)

    assert default_slot == streaming._TITLE_REFUSAL_PROFILE_DEFAULT
    assert unresolved_slot == streaming._TITLE_REFUSAL_PROFILE_UNRESOLVED
    # The default profile never inherits the unresolved slot, and vice versa.
    assert default_slot != unresolved_slot
    # An empty captured home is the unresolved slot, never the empty string.
    assert _slot("") == unresolved_slot
    assert _slot("   ") == unresolved_slot


def test_named_profiles_own_distinct_slots():
    from api.profiles import get_hermes_home_for_profile

    slot_a = _slot(str(get_hermes_home_for_profile("profile-a")))
    slot_b = _slot(str(get_hermes_home_for_profile("profile-b")))

    assert slot_a != slot_b
    assert slot_a != streaming._TITLE_REFUSAL_PROFILE_DEFAULT
    assert slot_b != streaming._TITLE_REFUSAL_PROFILE_DEFAULT
    assert slot_a != streaming._TITLE_REFUSAL_PROFILE_UNRESOLVED


def test_the_same_profile_home_always_resolves_to_the_same_slot():
    from api.profiles import get_hermes_home_for_profile

    home = str(get_hermes_home_for_profile("profile-a"))
    assert _slot(home) == _slot(home)
