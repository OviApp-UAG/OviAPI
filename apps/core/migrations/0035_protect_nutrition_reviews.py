from django.db import migrations


PROTECT = """
CREATE FUNCTION ovi_guard_nutrition_version() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status IN ('VALIDATED', 'REVOKED') THEN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'A reviewed nutrition version cannot be deleted' USING ERRCODE = 'check_violation';
        END IF;
        IF (to_jsonb(NEW) - ARRAY['status', 'version', 'updated_at', 'updated_by_id'])
                IS DISTINCT FROM (to_jsonb(OLD) - ARRAY['status', 'version', 'updated_at', 'updated_by_id'])
            OR (NEW.status <> OLD.status AND NOT (OLD.status = 'VALIDATED' AND NEW.status = 'REVOKED')) THEN
            RAISE EXCEPTION 'Create a new nutrition version to change reviewed content' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_nutrition_profile BEFORE UPDATE OR DELETE ON core_nutritionprofileversion
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_nutrition_version();
CREATE TRIGGER ovi_protect_formula BEFORE UPDATE OR DELETE ON core_formulaversion
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_nutrition_version();

CREATE FUNCTION ovi_guard_formula_components() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    previous_formula uuid;
    next_formula uuid;
    version_status text;
BEGIN
    IF TG_OP <> 'INSERT' THEN previous_formula := OLD.formula_id; END IF;
    IF TG_OP <> 'DELETE' THEN next_formula := NEW.formula_id; END IF;
    FOR version_status IN SELECT status FROM core_formulaversion
        WHERE id IN (previous_formula, next_formula) ORDER BY id FOR SHARE
    LOOP
        IF version_status IN ('VALIDATED', 'REVOKED') THEN
            RAISE EXCEPTION 'A reviewed formula composition cannot be changed' USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_formula_components BEFORE INSERT OR UPDATE OR DELETE ON core_formulacomponent
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_formula_components();

CREATE FUNCTION ovi_guard_ingredient_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'Create a new ingredient version to change its content' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_ingredient_revision BEFORE UPDATE ON core_ingredientversion
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_ingredient_revision();

CREATE FUNCTION ovi_guard_nutrition_review() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'A nutrition review cannot be deleted' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR
        (to_jsonb(NEW) - ARRAY['revoked_at', 'revoked_by_id', 'revocation_accreditation_id',
            'revocation_reason', 'version', 'updated_at', 'updated_by_id'])
        IS DISTINCT FROM
        (to_jsonb(OLD) - ARRAY['revoked_at', 'revoked_by_id', 'revocation_accreditation_id',
            'revocation_reason', 'version', 'updated_at', 'updated_by_id']) THEN
        RAISE EXCEPTION 'A nutrition review only admits a first revocation' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_nutrition_review BEFORE UPDATE OR DELETE ON core_nutritionreview
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_nutrition_review();

CREATE FUNCTION ovi_guard_nutrition_review_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        RAISE EXCEPTION 'A nutrition review document cannot be changed' USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM core_nutritionreview review
        JOIN core_evidencelink link ON link.id = NEW.link_id
        JOIN core_evidencefile file ON file.id = link.file_id
        LEFT JOIN core_nutritionprofileversion profile ON profile.id = review.profile_id
        LEFT JOIN core_formulaversion formula ON formula.id = review.formula_id
        WHERE review.id = NEW.review_id
            AND link.profile_version_id IS NOT DISTINCT FROM review.profile_id
            AND link.formula_version_id IS NOT DISTINCT FROM review.formula_id
            AND link.ranch_id = COALESCE(profile.ranch_id, formula.ranch_id)
            AND link.unlinked_at IS NULL AND file.ranch_id = link.ranch_id AND file.purpose = link.purpose
            AND file.status = 'AVAILABLE' AND file.content_type = 'application/pdf'
            AND COALESCE(profile.status, formula.status) = 'DRAFT'
    ) THEN
        RAISE EXCEPTION 'Review evidence must belong to the exact draft revision' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_nutrition_review_evidence BEFORE INSERT OR UPDATE OR DELETE ON core_nutritionreviewevidence
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_nutrition_review_evidence();

CREATE FUNCTION ovi_guard_nutrition_file_link() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.profile_version_id IS NOT NULL OR OLD.formula_version_id IS NOT NULL THEN
        RAISE EXCEPTION 'A nutrition report link cannot be rewritten' USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    IF NEW.profile_version_id IS NOT NULL OR NEW.formula_version_id IS NOT NULL THEN
        RAISE EXCEPTION 'A nutrition report requires a new link' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ovi_protect_nutrition_file_link BEFORE UPDATE OR DELETE ON core_evidencelink
    FOR EACH ROW EXECUTE FUNCTION ovi_guard_nutrition_file_link();
"""

UNPROTECT = """
DROP TRIGGER ovi_protect_nutrition_file_link ON core_evidencelink;
DROP TRIGGER ovi_protect_nutrition_review_evidence ON core_nutritionreviewevidence;
DROP TRIGGER ovi_protect_nutrition_review ON core_nutritionreview;
DROP TRIGGER ovi_protect_ingredient_revision ON core_ingredientversion;
DROP TRIGGER ovi_protect_formula_components ON core_formulacomponent;
DROP TRIGGER ovi_protect_formula ON core_formulaversion;
DROP TRIGGER ovi_protect_nutrition_profile ON core_nutritionprofileversion;
DROP FUNCTION ovi_guard_nutrition_file_link();
DROP FUNCTION ovi_guard_nutrition_review_evidence();
DROP FUNCTION ovi_guard_nutrition_review();
DROP FUNCTION ovi_guard_ingredient_revision();
DROP FUNCTION ovi_guard_formula_components();
DROP FUNCTION ovi_guard_nutrition_version();
"""


class Migration(migrations.Migration):
    dependencies = [('core', '0034_nutrition_professional_review')]

    operations = [migrations.RunSQL(PROTECT, reverse_sql=UNPROTECT)]
