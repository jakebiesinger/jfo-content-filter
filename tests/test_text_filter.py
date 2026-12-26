"""Tests for SubtitleTextFilter (profanity + Star Wars allowlist + human scream captions)."""

from jfo_filter.config import FilterConfig
from jfo_filter.text_filter import SubtitleTextFilter


def test_star_wars_allowlist_protects_scrapper_and_scunthorpe():
    cfg = FilterConfig()
    cfg.profanity.preset = "strict"
    cfg.profanity.text_style = "asterisks"
    flt = SubtitleTextFilter(cfg)

    clean_lines = [
        "Cal Kestis is a Scrapper on Bracca.",
        "Put on your helmet and check the cockpit.",
        "The Imperial assassin moved through the passage.",
        "Hello there! Watch for massive blast damage.",
    ]
    for line in clean_lines:
        res = flt.filter_text(line)
        assert not res.modified, f"False positive on: {line} -> {res.filtered}"


def test_profanity_styles_and_casing():
    # Star Wars lore replacement with casing preservation
    cfg = FilterConfig()
    cfg.profanity.preset = "strict"
    cfg.profanity.text_style = "star_wars"
    flt = SubtitleTextFilter(cfg)

    res = flt.filter_text("DAMN it! What the hell is that bastard doing? That's crap.")
    assert res.modified
    assert "KRIFF it!" in res.filtered
    assert "What the kriff" in res.filtered
    assert "sleemo" in res.filtered
    assert "poodoo" in res.filtered

    # Asterisks with preserved first letter
    cfg.profanity.text_style = "asterisks"
    cfg.profanity.preserve_first_letter = True
    flt = SubtitleTextFilter(cfg)
    res2 = flt.filter_text("Damn that bastard!")
    assert res2.filtered == "D*** that b******!"

    # Grawlix
    cfg.profanity.text_style = "grawlix"
    flt = SubtitleTextFilter(cfg)
    res3 = flt.filter_text("Hell no!")
    assert res3.filtered == "$#@! no!"

    # Redact
    cfg.profanity.text_style = "redact"
    flt = SubtitleTextFilter(cfg)
    res4 = flt.filter_text("This is crap.")
    assert res4.filtered == "This is [filtered]."

    # Remove with punctuation spacing cleanup
    cfg.profanity.text_style = "remove"
    flt = SubtitleTextFilter(cfg)
    res5 = flt.filter_text("Damn, watch out!")
    assert res5.filtered == ", watch out!" or "watch out!" in res5.filtered
    assert "damn" not in res5.filtered.lower()


def test_ue4_rich_text_tags_and_placeholders_preserved():
    cfg = FilterConfig()
    cfg.profanity.preset = "strict"
    cfg.profanity.text_style = "star_wars"
    flt = SubtitleTextFilter(cfg)

    line = "<Speaker>{SpeakerName}:</> <Bold>Damn</> that {EnemyType}!\\r\\nMove!"
    res = flt.filter_text(line)
    assert res.modified
    assert res.filtered == "<Speaker>{SpeakerName}:</> <Bold>Kriff</> that {EnemyType}!\\r\\nMove!"


def test_mild_preset_allows_damn_and_hell():
    cfg = FilterConfig()
    cfg.profanity.preset = "mild"
    cfg.profanity.text_style = "asterisks"
    flt = SubtitleTextFilter(cfg)

    assert not flt.filter_text("Damn, that was close to hell.").modified
    assert flt.filter_text("You bastard!").modified


def test_human_scream_closed_captions_filtered_but_non_human_kept():
    cfg = FilterConfig()
    cfg.profanity.enabled = False
    cfg.human_screams.enabled = True
    cfg.human_screams.filter_subtitles = True
    cfg.human_screams.subtitle_replacement = ""
    flt = SubtitleTextFilter(cfg)

    r1 = flt.filter_text("[STORMTROOPER SCREAMS IN PAIN] Watch the ledge!")
    assert r1.modified
    assert r1.filtered == "Watch the ledge!"
    assert r1.changes[0].category == "human_scream_caption"

    r2 = flt.filter_text("(screams) No!")
    assert r2.modified
    assert r2.filtered == "No!"

    # Non-human creature / droid cues must remain untouched
    r3 = flt.filter_text("[BD-1 BEEPS] [OGGDO SCREAMS] [CREATURE SHRIEKS]")
    assert not r3.modified
    assert r3.filtered == "[BD-1 BEEPS] [OGGDO SCREAMS] [CREATURE SHRIEKS]"

    # Disabled scream removal leaves human scream captions untouched
    cfg.human_screams.enabled = False
    flt_off = SubtitleTextFilter(cfg)
    assert not flt_off.filter_text("[SCREAMS]").modified
