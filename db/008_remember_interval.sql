CREATE OR REPLACE FUNCTION remember_interval(
  p_subject text,
  p_predicate text,
  p_object text,
  p_source bigint,
  p_valid_from timestamptz,
  p_valid_until timestamptz,
  p_confidence real DEFAULT 1.0,
  p_subject_type text DEFAULT 'person',
  p_object_type text DEFAULT 'thing'
)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE
  v_pred predicates%ROWTYPE;
  v_subj bigint;
  v_oe bigint;
  v_ot text;
  v_id bigint;
  v_new tstzrange := tstzrange(p_valid_from, p_valid_until, '[)');
  r facts%ROWTYPE;
BEGIN
  IF p_valid_until IS NOT NULL AND p_valid_until <= p_valid_from THEN
    RAISE EXCEPTION 'valid period end must be later than its start';
  END IF;

  SELECT * INTO v_pred FROM predicates WHERE name = lower(p_predicate);
  IF NOT FOUND THEN RAISE EXCEPTION 'unknown predicate: %', p_predicate; END IF;
  v_subj := ensure_entity(p_subject, p_subject_type);
  IF v_pred.value_type = 'entity' THEN
    v_oe := ensure_entity(p_object, p_object_type);
  ELSE
    v_ot := btrim(p_object);
  END IF;

  IF v_pred.is_single_valued THEN
    SELECT fact_id INTO v_id FROM facts
    WHERE subject_id = v_subj AND predicate_id = v_pred.predicate_id
      AND upper_inf(sys_period)
      AND object_entity_id IS NOT DISTINCT FROM v_oe
      AND object_text IS NOT DISTINCT FROM v_ot
      AND valid_period @> v_new;
    IF FOUND THEN RETURN v_id; END IF;

    FOR r IN
      SELECT * FROM facts
      WHERE subject_id = v_subj AND predicate_id = v_pred.predicate_id
        AND single_valued AND upper_inf(sys_period) AND valid_period && v_new
      ORDER BY lower(valid_period) FOR UPDATE
    LOOP
      UPDATE facts
      SET sys_period = tstzrange(lower(sys_period), memory_now(), '[)')
      WHERE fact_id = r.fact_id;

      IF lower(r.valid_period) < lower(v_new) THEN
        INSERT INTO facts (
          subject_id, predicate_id, object_entity_id, object_text,
          valid_period, confidence, source_id
        ) VALUES (
          r.subject_id, r.predicate_id, r.object_entity_id, r.object_text,
          tstzrange(lower(r.valid_period), lower(v_new), '[)'),
          r.confidence, r.source_id
        );
      END IF;

      IF NOT upper_inf(v_new)
         AND (upper_inf(r.valid_period) OR upper(r.valid_period) > upper(v_new)) THEN
        INSERT INTO facts (
          subject_id, predicate_id, object_entity_id, object_text,
          valid_period, confidence, source_id
        ) VALUES (
          r.subject_id, r.predicate_id, r.object_entity_id, r.object_text,
          tstzrange(
            upper(v_new),
            CASE WHEN upper_inf(r.valid_period) THEN NULL ELSE upper(r.valid_period) END,
            '[)'
          ),
          r.confidence, r.source_id
        );
      END IF;
    END LOOP;
  ELSE
    SELECT fact_id INTO v_id FROM facts
    WHERE subject_id = v_subj AND predicate_id = v_pred.predicate_id
      AND upper_inf(sys_period)
      AND object_entity_id IS NOT DISTINCT FROM v_oe
      AND object_text IS NOT DISTINCT FROM v_ot
      AND valid_period @> v_new;
    IF FOUND THEN RETURN v_id; END IF;
  END IF;

  INSERT INTO facts (
    subject_id, predicate_id, object_entity_id, object_text,
    valid_period, confidence, source_id
  ) VALUES (
    v_subj, v_pred.predicate_id, v_oe, v_ot,
    v_new, p_confidence, p_source
  )
  RETURNING fact_id INTO v_id;
  RETURN v_id;
END $$;
