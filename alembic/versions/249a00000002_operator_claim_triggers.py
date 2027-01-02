"""operator claim triggers

Revision ID: 249a00000002
Revises: 249a00000001
Create Date: 2027-01-01 17:55:48.088569

"""

from alembic import op
from alembic_utils.pg_function import PGFunction
from alembic_utils.pg_trigger import PGTrigger
from alembic_utils.reversible_op import CreateOp, DropOp

# revision identifiers, used by Alembic.
revision = "249a00000002"
down_revision = "249a00000001"
branch_labels = None
depends_on = None

MAINTAIN_EXTERNAL_IDENTITY_CLAIM = PGFunction(
    schema="public",
    signature="maintain_external_identity_claim()",
    definition=r"""RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    failed_constraint text;
BEGIN
    IF TG_RELID <> 'public.provider_identity'::regclass
       AND TG_RELID <> 'public.app_user'::regclass
       AND TG_RELID <> 'public.platform_operator'::regclass THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'unsupported identity claim source';
    END IF;
    IF TG_OP NOT IN ('INSERT', 'UPDATE') THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'unsupported identity claim operation';
    END IF;

    IF TG_RELID = 'public.provider_identity'::regclass THEN
        IF TG_OP = 'UPDATE'
           AND NEW.issuer IS NOT DISTINCT FROM OLD.issuer
           AND NEW.subject IS NOT DISTINCT FROM OLD.subject THEN
            RETURN NEW;
        END IF;
        IF TG_OP = 'UPDATE' THEN
            DELETE FROM public.identity_claim WHERE provider_identity_id = OLD.id;
        END IF;
        BEGIN
            INSERT INTO public.identity_claim (issuer, subject, provider_identity_id)
            VALUES (NEW.issuer, NEW.subject, NEW.id);
        EXCEPTION WHEN unique_violation THEN
            GET STACKED DIAGNOSTICS failed_constraint = CONSTRAINT_NAME;
            IF failed_constraint IN (
                'uq_identity_claim_issuer_subject',
                'uq_identity_claim_kratos_identity_id'
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '23505',
                    CONSTRAINT = 'uq_external_identity_claim',
                    MESSAGE = 'External identity is unavailable.';
            END IF;
            RAISE;
        END;
        RETURN NEW;
    ELSIF TG_RELID = 'public.app_user'::regclass THEN
        IF TG_OP = 'UPDATE'
           AND NEW.kratos_identity_id IS NOT DISTINCT FROM OLD.kratos_identity_id THEN
            RETURN NEW;
        END IF;
        IF TG_OP = 'UPDATE' AND OLD.kratos_identity_id IS NOT NULL THEN
            DELETE FROM public.identity_claim WHERE app_user_id = OLD.id;
        END IF;
        IF NEW.kratos_identity_id IS NOT NULL THEN
            BEGIN
                INSERT INTO public.identity_claim (kratos_identity_id, app_user_id)
                VALUES (NEW.kratos_identity_id, NEW.id);
            EXCEPTION WHEN unique_violation THEN
                GET STACKED DIAGNOSTICS failed_constraint = CONSTRAINT_NAME;
                IF failed_constraint IN (
                    'uq_identity_claim_issuer_subject',
                    'uq_identity_claim_kratos_identity_id'
                ) THEN
                    RAISE EXCEPTION USING
                        ERRCODE = '23505',
                        CONSTRAINT = 'uq_external_identity_claim',
                        MESSAGE = 'External identity is unavailable.';
                END IF;
                RAISE;
            END;
        END IF;
        RETURN NEW;
    ELSE
        IF TG_OP = 'UPDATE'
           AND NEW.issuer IS NOT DISTINCT FROM OLD.issuer
           AND NEW.subject IS NOT DISTINCT FROM OLD.subject
           AND NEW.kratos_identity_id IS NOT DISTINCT FROM OLD.kratos_identity_id THEN
            RETURN NEW;
        END IF;
        IF TG_OP = 'UPDATE' THEN
            RAISE EXCEPTION USING
                ERRCODE = '23505',
                CONSTRAINT = 'uq_external_identity_claim',
                MESSAGE = 'External identity is unavailable.';
        END IF;

        IF NEW.kratos_identity_id IS NOT NULL THEN
            IF EXISTS (
                SELECT 1 FROM public.app_user
                WHERE kratos_identity_id = NEW.kratos_identity_id
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '23505',
                    CONSTRAINT = 'uq_external_identity_claim',
                    MESSAGE = 'External identity is unavailable.';
            END IF;
        ELSE
            IF EXISTS (
                SELECT 1 FROM public.provider_identity
                WHERE issuer = NEW.issuer AND subject = NEW.subject
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '23505',
                    CONSTRAINT = 'uq_external_identity_claim',
                    MESSAGE = 'External identity is unavailable.';
            END IF;
        END IF;

        BEGIN
            INSERT INTO public.identity_claim (
                issuer,
                subject,
                kratos_identity_id,
                platform_operator_id
            ) VALUES (
                CASE WHEN NEW.kratos_identity_id IS NULL THEN NEW.issuer ELSE NULL END,
                NEW.subject,
                NEW.kratos_identity_id,
                NEW.id
            );
        EXCEPTION WHEN unique_violation THEN
            GET STACKED DIAGNOSTICS failed_constraint = CONSTRAINT_NAME;
            IF failed_constraint IN (
                'uq_identity_claim_issuer_subject',
                'uq_identity_claim_kratos_identity_id'
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '23505',
                    CONSTRAINT = 'uq_external_identity_claim',
                    MESSAGE = 'External identity is unavailable.';
            END IF;
            RAISE;
        END;
        RETURN NEW;
    END IF;
END;
$$""",
)

GUARD_PLATFORM_OPERATOR_IDENTITY = PGFunction(
    schema="public",
    signature="guard_platform_operator_identity()",
    definition=r"""RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF TG_RELID <> 'public.platform_operator'::regclass OR TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'unsupported operator identity operation';
    END IF;
    IF NEW.issuer IS DISTINCT FROM OLD.issuer
       OR NEW.subject IS DISTINCT FROM OLD.subject
       OR NEW.kratos_identity_id IS DISTINCT FROM OLD.kratos_identity_id THEN
        RAISE EXCEPTION USING
            ERRCODE = '23505',
            CONSTRAINT = 'uq_external_identity_claim',
            MESSAGE = 'External identity is unavailable.';
    END IF;
    RETURN NEW;
END;
$$""",
)

PLATFORM_OPERATOR_UPDATED_AT = PGTrigger(
    schema="public",
    signature="platform_operator_set_updated_at",
    on_entity="public.platform_operator",
    is_constraint=False,
    definition="BEFORE UPDATE ON public.platform_operator FOR EACH ROW EXECUTE FUNCTION set_updated_at()",
)
IDENTITY_CLAIM_UPDATED_AT = PGTrigger(
    schema="public",
    signature="identity_claim_set_updated_at",
    on_entity="public.identity_claim",
    is_constraint=False,
    definition="BEFORE UPDATE ON public.identity_claim FOR EACH ROW EXECUTE FUNCTION set_updated_at()",
)
PROVIDER_IDENTITY_CLAIM_GUARD = PGTrigger(
    schema="public",
    signature="provider_identity_claim_guard",
    on_entity="public.provider_identity",
    is_constraint=False,
    definition=(
        "AFTER INSERT OR UPDATE OF issuer, subject ON public.provider_identity "
        "FOR EACH ROW EXECUTE FUNCTION public.maintain_external_identity_claim()"
    ),
)
APP_USER_IDENTITY_CLAIM_GUARD = PGTrigger(
    schema="public",
    signature="app_user_identity_claim_guard",
    on_entity="public.app_user",
    is_constraint=False,
    definition=(
        "AFTER INSERT OR UPDATE OF kratos_identity_id ON public.app_user "
        "FOR EACH ROW EXECUTE FUNCTION public.maintain_external_identity_claim()"
    ),
)
PLATFORM_OPERATOR_IDENTITY_CLAIM_GUARD = PGTrigger(
    schema="public",
    signature="platform_operator_identity_claim_guard",
    on_entity="public.platform_operator",
    is_constraint=False,
    definition=(
        "AFTER INSERT OR UPDATE OF issuer, subject, kratos_identity_id ON public.platform_operator "
        "FOR EACH ROW EXECUTE FUNCTION public.maintain_external_identity_claim()"
    ),
)
PLATFORM_OPERATOR_IDENTITY_IMMUTABLE = PGTrigger(
    schema="public",
    signature="platform_operator_identity_immutable",
    on_entity="public.platform_operator",
    is_constraint=False,
    definition=(
        "BEFORE UPDATE OF issuer, subject, kratos_identity_id ON public.platform_operator "
        "FOR EACH ROW EXECUTE FUNCTION public.guard_platform_operator_identity()"
    ),
)


def upgrade() -> None:
    for entity in (
        PLATFORM_OPERATOR_UPDATED_AT,
        IDENTITY_CLAIM_UPDATED_AT,
        MAINTAIN_EXTERNAL_IDENTITY_CLAIM,
        GUARD_PLATFORM_OPERATOR_IDENTITY,
        PROVIDER_IDENTITY_CLAIM_GUARD,
        APP_USER_IDENTITY_CLAIM_GUARD,
        PLATFORM_OPERATOR_IDENTITY_CLAIM_GUARD,
        PLATFORM_OPERATOR_IDENTITY_IMMUTABLE,
    ):
        op.invoke(CreateOp(entity))


def downgrade() -> None:
    for entity in (
        PLATFORM_OPERATOR_IDENTITY_IMMUTABLE,
        PLATFORM_OPERATOR_IDENTITY_CLAIM_GUARD,
        APP_USER_IDENTITY_CLAIM_GUARD,
        PROVIDER_IDENTITY_CLAIM_GUARD,
        GUARD_PLATFORM_OPERATOR_IDENTITY,
        MAINTAIN_EXTERNAL_IDENTITY_CLAIM,
        IDENTITY_CLAIM_UPDATED_AT,
        PLATFORM_OPERATOR_UPDATED_AT,
    ):
        op.invoke(DropOp(entity))
