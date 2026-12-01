from datetime import UTC, datetime

from app.integrations.edesy.prompts.call_variables import build_web_enquiry_variables, web_enquiry_intro
from app.models.web_enquiry import WebEnquiry


def _enquiry(**fields) -> WebEnquiry:
    base = dict(
        reference="WEB-TEST01",
        request_id="r" * 32,
        form_type="contact",
        full_name="Asha",
        phone_number="+919876543210",
        consent_at=datetime.now(UTC),
        person_id="p1",
        person_created=True,
        call_decision="scheduled",
    )
    base.update(fields)
    return WebEnquiry(**base)


def test_intro_with_and_without_topic():
    assert web_enquiry_intro("Knee pain") == "Tame amaari website par Knee pain mate request mokli hati."
    assert web_enquiry_intro("") == "Tame amaari website par request mokli hati."


def test_topic_is_cleaned_before_it_is_spoken():
    variables = build_web_enquiry_variables(
        _enquiry(form_type="teleconsult_booking", problem='  back pain\n "since 2 years".  ')
    )
    assert variables["web_enquiry_topic"] == "back pain since 2 years"
    assert variables["web_enquiry_intro"] == "Tame amaari website par back pain since 2 years mate request mokli hati."


def test_report_form_and_missing_enquiry_use_the_plain_intro():
    assert build_web_enquiry_variables(_enquiry(form_type="report_upload"))["web_enquiry_intro"] == (
        "Tame amaari website par request mokli hati."
    )
    assert build_web_enquiry_variables(None)["web_enquiry_intro"] == "Tame amaari website par request mokli hati."
