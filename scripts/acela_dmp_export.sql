-- ACELA DMP export for scripts/import_acela_dmp.py
-- REAL schema (verified against github.com/mskcc/acel @ main, 2026-12):
--   bam table (Hibernate): dmp_id, anon_id, cmo_id, active, metadata (jsonb),
--   path_mirror, path_dms, path_bam_fs, path_checks (jsonb), mirror_status,
--   file_type, file_group
--
-- Envelope shape == BamResponse / BamOutboxFactory payload:
--   path       <- path_mirror  (the API and the outbox both use path_mirror)
--   metadata   <- metadata jsonb verbatim (BamMetadata: sample, type,
--                patient{cmo,dmp}, anon_id, assay, cmo_assay, external_id,
--                coverage, project_name, part_c_consent, sample_type,
--                tumor_type, tissue_type, primary_site, metastasis_site,
--                somatic_calling_status, major/minor_allele_contamination,
--                updated, imported, version, active)
--                The direct-DB export injects column-only values on top
--                of the verbatim jsonb (|| — the injected value wins any
--                same-named key): consent (see below) plus the BAM-
--                registry keys change_seq / bam_id / active
--                (BAM_REGISTRY_TICKETS.md C2 — the backfill MUST stamp
--                change_seq or the live compare-and-skip guard is blind
--                on backfilled rows; bam_id = bam.id, provenance only;
--                this export selects active=true only, so tombstones
--                never ride the backfill).
--   pathChecks <- path_checks jsonb MINUS bam_fs: PathChecks.bam_fs is
--                @JsonIgnore'd in the API/outbox payload, and syzygy's
--                flatten_acela_record requires EVERY present check to be
--                "OK" for bam_exists=1 — a stored UNCHECKED bam_fs entry
--                would zero out bam_exists for every row if passed through.
--
-- Dedup: one row per dmp_id (syzygy upserts on metadata.sample == dmp_id);
-- newest row wins if duplicates exist. Only active rows (active=false is
-- ACELA's soft-delete).

SELECT json_build_object(
    'path',       b.path_mirror,
    'metadata',   b.metadata || jsonb_build_object(
        -- Real consent status (verified 2026-12-07 against ACELA prod):
        -- bam.consent boolean, NOT NULL, distinct from part_c_consent
        -- (superset: part_c=1 => consent=t, plus 273k consent=t/part_c=0).
        -- Column-only: NOT in ACELA's API/outbox payload (entity lacks it),
        -- so the direct-DB export is the ONLY carrier until ACELA maps it.
        'consent', b.consent,
        -- BAM registry (BAM_REGISTRY_TICKETS.md C2): change_seq stamps
        -- every backfilled row so the live compare-and-skip guard is
        -- not blind on them; bam_id = ACELA's bam.id (syzygy stores it
        -- in additional_metadata, not a column); active = the source-
        -- deletion flag (False = keep the row but never pair it). The
        -- injected column values win any same-named keys already in
        -- the metadata jsonb.
        'change_seq', b.change_seq,
        'bam_id',    b.id,
        'active',    b.active,
        -- coverage: ACELA models it as int (0 = never reported), but the
        -- reference key file uses the string 'NA' for missing coverage and
-- syzygy treats NULL/'NA' as a distinct warning-4 case (never 0).
        -- CONFIRM WITH ACELA: if 0 means "no data", keep this CASE; if 0 is
        -- a real measurement, delete the CASE and coverage passes verbatim.
        'coverage', CASE WHEN (b.metadata->>'coverage') IN ('0', 'null')
                         THEN 'NA' ELSE b.metadata->>'coverage' END
    ),
    'pathChecks', b.path_checks - 'bam_fs'
)::text AS payload
FROM bam b
WHERE b.active = true
  AND b.dmp_id IS NOT NULL AND b.dmp_id <> ''
  AND b.id IN (SELECT MAX(id) FROM bam
               WHERE active = true GROUP BY dmp_id);

-- Sanity checks to run FIRST, read-only, before the import:
--   SELECT count(*) FROM bam WHERE active = true;                    -- row target
--   SELECT count(DISTINCT dmp_id) FROM bam WHERE active = true;      -- must equal above (else dedup matters)
--   SELECT metadata->>'type' AS t, count(*) FROM bam WHERE active = true GROUP BY 1;  -- must be only T/N
--   SELECT count(*) FROM bam WHERE active = true AND (metadata->>'sample') IS DISTINCT FROM dmp_id;  -- sample/dmp_id divergence
--   SELECT path_checks->'mirror'->>'status' AS s, count(*) FROM bam WHERE active = true GROUP BY 1;  -- bam_exists distribution
--   SELECT count(*) FROM bam WHERE active = true AND change_seq IS NULL;  -- rows the backfill would leave guard-blind (want 0)
