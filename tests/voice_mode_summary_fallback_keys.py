"""Voice-mode summary keys that live in the ``en`` locale only.

``spoken_summary_label`` and the voice-mode summary setting copy are new
user-facing strings. Per docs/GUIDELINES.md section 8 they belong in ``LOCALES.en``
and ride the existing ``t()`` fallback (``_locale[key] ?? LOCALES.en[key]``)
instead of being pasted into every translated locale block as a second source
of truth. The locale coverage tests use this set to record the omission.
"""

VOICE_MODE_SUMMARY_FALLBACK_KEYS = (
    "spoken_summary_label",
    "settings_label_voice_mode_summary",
    "settings_desc_voice_mode_summary",
    "settings_voice_summary_off",
    "settings_voice_summary_short",
    "settings_voice_summary_detailed",
)
