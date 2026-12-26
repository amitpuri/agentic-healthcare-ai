"""Regression tests for the rule-based medication and decision-support screen.

Every case below was a real defect found while reviewing the first version of the
engine: missed brand names, allergy/discontinued mentions counted as therapy,
negated findings treated as present, and "none" reported for unassessed input.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from clinical_rules import assess, check_medications, identify_medications  # noqa: E402


def rule_ids(text):
    return {i["rule_id"] for i in check_medications(text)["interactions"]}


def ingredients(text):
    return {m["ingredient"] for m in identify_medications(text)}


# --- recognition -------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("Coumadin, Advil", {"warfarin", "ibuprofen"}),
    ("Lisinopril 20 MG Oral Tablet; Zoloft", {"lisinopril", "sertraline"}),
    ("Entresto", {"sacubitril", "valsartan"}),
    ("insulin glargine 20 units", {"insulin glargine"}),  # not also bare "insulin"
])
def test_brand_and_generic_names_resolve(text, expected):
    assert ingredients(text) == expected


# --- context: allergy / discontinued / history -------------------------------

@pytest.mark.parametrize("text", [
    "Allergies: ibuprofen. Current: warfarin",
    "Allergies: ibuprofen, Current: warfarin",
    "Allergic to penicillin, ibuprofen, taking warfarin",
    "warfarin 5mg; ibuprofen (stopped 2019)",
    "Stopped ibuprofen, continue warfarin",
])
def test_non_active_mentions_do_not_create_interactions(text):
    result = check_medications(text)
    assert result["medications_evaluated"] == ["warfarin"]
    assert result["interactions"] == []
    assert [e["ingredient"] for e in result["excluded_mentions"]] == ["ibuprofen"]


def test_active_pair_still_flagged_when_other_clause_is_excluded():
    assert "anticoagulant-nsaid" in rule_ids("Warfarin; ibuprofen")


# --- interactions that were missing ------------------------------------------

@pytest.mark.parametrize("text,rule", [
    ("warfarin, amiodarone", "warfarin-inr-potentiator"),
    ("warfarin and Bactrim", "warfarin-inr-potentiator"),
    ("lisinopril, trimethoprim-sulfamethoxazole", "raas-trimethoprim"),
    ("nitroglycerin, sildenafil", "nitrate-pde5-inhibitor"),
    ("sacubitril/valsartan, lisinopril", "ace-inhibitor-arni"),
    ("Coumadin, Advil", "anticoagulant-nsaid"),
])
def test_interaction_detected(text, rule):
    assert rule in rule_ids(text)


def test_contraindicated_ranks_first():
    assert check_medications("sacubitril/valsartan, lisinopril")["highest_severity"] == "contraindicated"


# --- never imply "safe" when nothing was assessed ----------------------------

def test_unrecognised_input_is_not_reported_as_none():
    assert check_medications("some unlisted drug 10mg")["highest_severity"] == "not_assessed"
    assert check_medications("")["highest_severity"] == "not_assessed"


def test_recognised_without_interaction_is_none_identified_not_none():
    assert check_medications("metformin")["highest_severity"] == "none_identified"


# --- negation in decision support --------------------------------------------

@pytest.mark.parametrize("text", [
    "Patient denies chest pain or shortness of breath",
    "No history of diabetes. eGFR 105, normal",
    "No diabetes, hypertension or CKD",
    "family history of heart failure",
])
def test_negated_findings_are_not_asserted(text):
    result = assess(text)
    assert result["red_flags"] == []
    assert result["conditions_identified"] == []
    assert result["urgency_level"] == "routine"


@pytest.mark.parametrize("text", [
    "Chest pain on exertion",
    "Denies fever, chest pain",           # comma ends the negation: stay on the safe side
    "denies fever but reports dyspnea",   # new assertion ends the negation
])
def test_real_red_flags_still_escalate(text):
    assert assess(text)["urgency_level"] == "emergent"


def test_lab_names_alone_are_not_diagnoses():
    assert assess("HbA1c 5.4, eGFR 98")["conditions_identified"] == []


def test_poorly_controlled_diabetes_is_not_negated():
    assert assess("Not well controlled diabetes")["conditions_identified"] == ["diabetes"]
