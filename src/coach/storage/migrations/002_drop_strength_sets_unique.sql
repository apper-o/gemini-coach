-- 002_drop_strength_sets_unique.sql:
-- Usuwa nadmiernie restrykcyjny UNIQUE (session_id, exercise_name, set_number)
-- (to samo ćwiczenie i numer serii może legalnie wystąpić wielokrotnie w jednej sesji)
-- oraz dodaje set_order do zachowania dokładnej kolejności serii.

ALTER TABLE strength_sets
    DROP CONSTRAINT IF EXISTS strength_sets_session_id_exercise_name_set_number_key;

ALTER TABLE strength_sets
    ADD COLUMN IF NOT EXISTS set_order INTEGER NOT NULL DEFAULT 0;
