"""Tests for unified evidence-ledger types and coordinate mappings."""

from __future__ import annotations

import math

import pytest

from wuwaterm.evidence import (
    CanonicalSourceView,
    EntityCardRef,
    EvidenceLedger,
    EvidenceMention,
    SenseCandidate,
)


def _sense(
    *,
    entity_id: str = "role:1203",
    entity_type: str = "resonator",
    field_role: str = "resonator",
    zh_hans: str = "今汐",
    zh_hant: str = "今汐",
    en: str = "Jinhsi",
    prior: float | None = 0.9,
    provenance_keys: tuple[str, ...] = ("RoleInfo_1203_Name",),
) -> SenseCandidate:
    return SenseCandidate(
        entity_id=entity_id,
        entity_type=entity_type,
        field_role=field_role,  # type: ignore[arg-type]
        zh_hans=zh_hans,
        zh_hant=zh_hant,
        en=en,
        prior=prior,
        provenance_keys=provenance_keys,
    )


class TestCanonicalSourceView:
    def test_crlf_nfkc_and_cjk_mixed_bidirectional_mapping(self) -> None:
        source = "ＡＢ　Ｃ\r\n今汐  Jinhsi\r\n\u2028𠮷 ﬁre"
        view = CanonicalSourceView.from_source(source)

        assert view.lf == "ＡＢ　Ｃ\n今汐  Jinhsi\n\n𠮷 ﬁre"
        assert view.match_text == "AB C\n今汐 Jinhsi\n\n𠮷 fire"

        for token, expected_source in (
            ("AB", "ＡＢ"),
            ("C", "Ｃ"),
            ("今汐", "今汐"),
            ("Jinhsi", "Jinhsi"),
            ("𠮷", "𠮷"),
            ("fire", "ﬁre"),
        ):
            m_start = view.match_text.index(token)
            m_end = m_start + len(token)
            src_span = view.to_source_span(m_start, m_end, space="match")
            assert view.slice_source(src_span) == expected_source

    def test_rejects_interior_nfkc_expansion_and_crlf_split(self) -> None:
        view = CanonicalSourceView.from_source("a\r\nﬁre   z")
        assert view.match_text == "a\nfire z"

        with pytest.raises(ValueError, match="raw source boundaries"):
            view.to_source_span(2, 3, space="match")  # 'f' inside 'ﬁ'
        with pytest.raises(ValueError, match="raw source boundaries"):
            view.to_source_span(3, 4, space="match")  # 'i' inside 'ﬁ'

    def test_consecutive_and_cr_crlf_line_endings(self) -> None:
        source = "x\r\r\n\r\ny"
        view = CanonicalSourceView.from_source(source)
        assert view.lf == "x\n\n\ny"

        y_src = view.to_source_span(4, 5, space="lf")
        assert view.slice_source(y_src) == "y"

    def test_cut_between_crlf_stays_addressable_in_match_view(self) -> None:
        view = CanonicalSourceView.from_source("a\r\nb", cuts={2})
        assert view.match_text == "a \nb"
        assert view.to_source_span(0, 2, space="match") == (0, 2)
        assert view.to_source_span(2, 4, space="match") == (2, 4)

    def test_identity_fast_path_for_normalized_text(self) -> None:
        source = "Jinhsi 乘霄山"
        view = CanonicalSourceView.from_source(source)
        assert view.lf == source
        assert view.match_text == source
        assert view.to_source_span(0, 6) == (0, 6)

    def test_coordinate_maps_are_immutable(self) -> None:
        view = CanonicalSourceView.from_source("ＡＢ  C\r\n今汐")
        with pytest.raises(TypeError):
            view._match_to_source[0] = 99  # type: ignore[index]


class TestEvidenceInvariants:
    def test_span_validation(self) -> None:
        for bad_span in ((-1, 2), (2, 2), (3, 1)):
            with pytest.raises(ValueError, match="span"):
                EvidenceMention(
                    mention_id="m1",
                    span=bad_span,
                    surface="x",
                    script="en",
                    candidates=(),
                    linked_sense=None,
                    decision="ordinary",
                    decided_by="negative_shield",
                    obligation="none",
                )

    def test_linked_requires_linked_sense(self) -> None:
        with pytest.raises(ValueError, match="linked_sense"):
            EvidenceMention(
                mention_id="m1",
                span=(0, 2),
                surface="今汐",
                script="zh-Hans",
                candidates=(_sense(),),
                linked_sense=None,
                decision="linked",
                decided_by="exact_official",
                obligation="required",
            )

    def test_linked_sense_must_belong_to_candidates(self) -> None:
        other = _sense(entity_id="role:1205", zh_hans="长离", zh_hant="長離", en="Changli")
        with pytest.raises(ValueError, match="belong to candidates"):
            EvidenceMention(
                mention_id="m1",
                span=(0, 2),
                surface="今汐",
                script="zh-Hans",
                candidates=(_sense(),),
                linked_sense=other,
                decision="linked",
                decided_by="exact_official",
                obligation="required",
            )

    @pytest.mark.parametrize("decision", ("ambiguous", "ordinary", "rejected"))
    def test_non_linked_decision_rejects_linked_sense(self, decision: str) -> None:
        sense = _sense()
        with pytest.raises(ValueError, match="linked_sense=None"):
            EvidenceMention(
                mention_id="m1",
                span=(0, 2),
                surface="今汐",
                script="zh-Hans",
                candidates=(sense,),
                linked_sense=sense,
                decision=decision,  # type: ignore[arg-type]
                decided_by="prior_local" if decision == "ambiguous" else "negative_shield",
                obligation="optional" if decision == "ambiguous" else "none",
            )

    @pytest.mark.parametrize("field_role", ("role_nickname", "outfit_subtitle", "item_name"))
    def test_archive_alias_field_roles_are_accepted(self, field_role: str) -> None:
        sense = _sense(field_role=field_role)
        assert sense.field_role == field_role
        card = EntityCardRef(
            card_id=f"c:{field_role}",
            entity_id="e:1",
            entity_type="item",
            field_role=field_role,
            names={"zh-Hans": "词条"},
        )
        assert card.field_role == field_role

    @pytest.mark.parametrize("decision", ("ordinary", "rejected"))
    @pytest.mark.parametrize("obligation", ("required", "preferred", "optional"))
    def test_ordinary_and_rejected_must_have_none_obligation(
        self, decision: str, obligation: str
    ) -> None:
        with pytest.raises(ValueError, match="obligation='none'"):
            EvidenceMention(
                mention_id="m1",
                span=(0, 2),
                surface="今汐",
                script="zh-Hans",
                candidates=(),
                linked_sense=None,
                decision=decision,  # type: ignore[arg-type]
                decided_by="negative_shield",
                obligation=obligation,  # type: ignore[arg-type]
            )

    def test_ambiguous_cannot_be_required(self) -> None:
        with pytest.raises(ValueError, match="ambiguous"):
            EvidenceMention(
                mention_id="m1",
                span=(0, 4),
                surface="Echo",
                script="en",
                candidates=(_sense(entity_id="echo:1", entity_type="echo", field_role="echo"),),
                linked_sense=None,
                decision="ambiguous",
                decided_by="prior_local",
                obligation="required",
            )

    @pytest.mark.parametrize("bad_prior", (math.nan, math.inf, -math.inf))
    def test_sense_candidate_rejects_non_finite_prior(self, bad_prior: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            _sense(prior=bad_prior)

    def test_card_ref_mappings_are_immutable(self) -> None:
        raw_names = {"zh-Hans": "今汐", "en": "Jinhsi"}
        card = EntityCardRef(
            card_id="role:1203",
            entity_id="role:1203",
            entity_type="resonator",
            field_role="resonator",
            names=raw_names,
            pronoun="she/her",
            relations=(("belongs_to", "country:1"),),
        )
        raw_names["en"] = "mutated"
        assert card.names["en"] == "Jinhsi"
        with pytest.raises(TypeError):
            card.names["en"] = "nope"  # type: ignore[index]


class TestLedgerProjections:
    def test_ledger_projections_enforce_obligation_boundaries(self) -> None:
        source = "今汐 uses Echo and Rover meets CV."
        view = CanonicalSourceView.from_source(source)

        jinhsi = _sense()
        echo_a = _sense(
            entity_id="echo:1",
            entity_type="echo",
            field_role="echo",
            zh_hans="声骸",
            zh_hant="聲骸",
            en="Echo",
            provenance_keys=("kb:echo:1",),
        )
        echo_b = _sense(
            entity_id="term:9",
            entity_type="term",
            field_role="glossary_term",
            zh_hans="回响",
            zh_hant="迴響",
            en="echo",
            provenance_keys=("kb:echo:1", "kb:term:9"),
        )
        rover = _sense(
            entity_id="role:1401",
            entity_type="resonator",
            field_role="resonator",
            zh_hans="漂泊者",
            zh_hant="漂泊者",
            en="Rover",
            provenance_keys=("RoleInfo_1401_Name",),
        )

        m_required = EvidenceMention(
            mention_id="m_req",
            span=(0, 2),
            surface="今汐",
            script="zh-Hans",
            candidates=(jinhsi,),
            linked_sense=jinhsi,
            decision="linked",
            decided_by="exact_official",
            obligation="required",
            card_refs=("role:1203",),
        )
        m_preferred = EvidenceMention(
            mention_id="m_pref",
            span=(8, 12),
            surface="Echo",
            script="en",
            candidates=(echo_a, echo_b),
            linked_sense=None,
            decision="ambiguous",
            decided_by="prior_local",
            obligation="preferred",
            semantic_note="Prefer game Echo when referring to equipped absorbable.",
        )
        m_optional = EvidenceMention(
            mention_id="m_opt",
            span=(17, 22),
            surface="Rover",
            script="en",
            candidates=(rover,),
            linked_sense=rover,
            decision="linked",
            decided_by="user_glossary",
            obligation="optional",
        )
        m_ordinary = EvidenceMention(
            mention_id="m_ord",
            span=(13, 16),
            surface="and",
            script="en",
            candidates=(),
            linked_sense=None,
            decision="ordinary",
            decided_by="negative_shield",
            obligation="none",
        )
        m_cv = EvidenceMention(
            mention_id="m_cv",
            span=(29, 31),
            surface="CV",
            script="en",
            candidates=(),
            linked_sense=None,
            decision="rejected",
            decided_by="negative_shield",
            obligation="none",
        )

        jinhsi_card = EntityCardRef(
            card_id="role:1203",
            entity_id="role:1203",
            entity_type="resonator",
            field_role="resonator",
            names={"zh-Hans": "今汐", "en": "Jinhsi"},
        )
        ledger = EvidenceLedger(
            source_view=view,
            mentions=(m_required, m_preferred, m_optional, m_ordinary, m_cv),
            cards=(jinhsi_card,),
        )

        assert ledger.required_post_verify_mentions() == (m_required,)
        assert ledger.preferred_review_mentions() == (m_preferred,)
        assert ledger.prompt_mentions() == (m_required, m_preferred, m_optional)

    def test_ledger_rejects_duplicate_ids_and_dangling_card_refs(self) -> None:
        view = CanonicalSourceView.from_source("今汐")
        card = EntityCardRef(
            card_id="role:1203",
            entity_id="role:1203",
            entity_type="resonator",
            field_role="resonator",
            names={"zh-Hans": "今汐", "en": "Jinhsi"},
        )
        m1 = EvidenceMention(
            mention_id="m_dup",
            span=(0, 2),
            surface="今汐",
            script="zh-Hans",
            candidates=(),
            linked_sense=None,
            decision="ordinary",
            decided_by="negative_shield",
            obligation="none",
        )
        m2 = EvidenceMention(
            mention_id="m_dup",
            span=(0, 2),
            surface="今汐",
            script="zh-Hans",
            candidates=(),
            linked_sense=None,
            decision="ordinary",
            decided_by="negative_shield",
            obligation="none",
        )
        with pytest.raises(ValueError, match="Duplicate mention_id"):
            EvidenceLedger(source_view=view, mentions=(m1, m2))

        with pytest.raises(ValueError, match="Duplicate card_id"):
            EvidenceLedger(source_view=view, cards=(card, card))

        m_dangling = EvidenceMention(
            mention_id="m_dang",
            span=(0, 2),
            surface="今汐",
            script="zh-Hans",
            candidates=(),
            linked_sense=None,
            decision="ordinary",
            decided_by="negative_shield",
            obligation="none",
            card_refs=("role:missing",),
        )
        with pytest.raises(ValueError, match="missing card_id"):
            EvidenceLedger(source_view=view, mentions=(m_dangling,), cards=(card,))

    def test_ledger_rejects_surface_mismatch(self) -> None:
        view = CanonicalSourceView.from_source("今汐")
        m_bad = EvidenceMention(
            mention_id="m_bad",
            span=(0, 2),
            surface="长离",
            script="zh-Hans",
            candidates=(),
            linked_sense=None,
            decision="ordinary",
            decided_by="negative_shield",
            obligation="none",
        )
        with pytest.raises(ValueError, match="does not match source slice"):
            EvidenceLedger(source_view=view, mentions=(m_bad,))
