"""Interpretable naming, commercial-fit and evidence components."""

from .model import file_list, literal


COMPONENTS = (
    "brandability", "memorability", "pronounceability", "spelling", "length", "frequency", "meaning",
    "professional", "technology", "artificial_intelligence", "science", "commercial", "distinctiveness",
    "international", "hyphen", "negative", "trademark", "availability", "dual_extension", "registration_cost", "renewal_cost",
)
OPEN = "('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE')"
VIABLE = "('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE','POTENTIALLY_AVAILABLE','UNKNOWN','VERIFICATION_FAILED')"
AVAILABLE_OR_POTENTIAL = "('CONFIRMED_AVAILABLE','PREMIUM_AVAILABLE','POTENTIALLY_AVAILABLE')"
TRADEMARK_INDEX_VERSION = 2


def load_trademark_cases(db, sources, inputs):
    acquired = [(source, inputs / source["file"]) for source in sources
                if source["format"] == "uspto_parquet" and (inputs / source["file"]).is_file()]
    if not acquired:
        db.execute("CREATE OR REPLACE TABLE us_word_marks(label VARCHAR, status VARCHAR, case_count UBIGINT, example_serial VARCHAR)")
        return {"partitions": 0, "case_files": 0, "label_rows": 0}
    newest = max(source.get("snapshot", "") for source, _ in acquired)
    selected = [path for source, path in acquired if source.get("snapshot", "") == newest]
    source_sql = f"read_parquet({file_list(selected)}, union_by_name=true)"
    count, = db.execute(f"SELECT count(*) FROM {source_sql}").fetchone()
    db.execute(f"""CREATE OR REPLACE TEMP TABLE trademark_terms AS
      WITH cleaned AS (
        SELECT regexp_replace(lower(strip_accents(mark_id_char)), '[^a-z0-9]', '', 'g') AS label,
            CASE WHEN cancel_dt IS NOT NULL OR abandon_dt IS NOT NULL THEN 'closed_in_snapshot'
                 WHEN registration_dt IS NOT NULL THEN 'registered_in_snapshot' ELSE 'application_in_snapshot' END AS status,
            serial_no
        FROM {source_sql} WHERE mark_id_char IS NOT NULL AND mark_draw_cd IN ('1','3','4','5')
      ) SELECT label, status, serial_no, (hash(label)%8)::UTINYINT AS shard
        FROM cleaned WHERE regexp_matches(label, '[a-z].*[a-z]') AND length(label)<=63""")
    for shard in range(8):
        command = "CREATE OR REPLACE TABLE us_word_marks AS" if shard == 0 else "INSERT INTO us_word_marks"
        db.execute(f"""{command} SELECT label, status, count(*)::UBIGINT AS case_count, min(serial_no) AS example_serial
          FROM trademark_terms WHERE shard={shard} GROUP BY label, status""")
    db.execute("DROP TABLE trademark_terms")
    return {"partitions": len(selected), "case_files": count, "snapshot": newest, "excluded_older_files": len(acquired)-len(selected),
            "label_rows": db.execute("SELECT count(*) FROM us_word_marks").fetchall()[0][0]}


def build_scoring(db, config):
    weights = config["weights"]
    if set(weights) != set(COMPONENTS) or any(type(v) not in {float, int} or not 0 <= v <= 100 for v in weights.values()) or not sum(weights.values()):
        raise ValueError("Scoring weights must contain every documented component and have a positive sum")
    db.execute("CREATE OR REPLACE MACRO clamp_score(s) AS greatest(0, least(100, s))")
    db.execute("""CREATE OR REPLACE TABLE word_scores AS
      WITH linguistic AS (
        SELECT word_id, base_word, lexical_single_word, lexical_trust,
            length(regexp_replace(base_word, '[^aeiouy]', '', 'g'))::DOUBLE / length(base_word) AS vowel_ratio,
            length(base_word) AS stem_length, cmu_pronunciation,
            regexp_matches(base_word, '[0-9]') AS contains_digits,
            regexp_matches(base_word, '[^aeiouy0-9-]{5}') AS difficult_cluster,
            CASE WHEN word_frequency IS NOT NULL THEN clamp_score(word_frequency*18-18)
              WHEN vocabulary_familiarity IS NOT NULL THEN clamp_score((vocabulary_familiarity-0.35)*130)
              WHEN subtitle_count IS NOT NULL THEN clamp_score(15*log10(subtitle_count+1)) END AS frequency_signal,
            word_definition IS NOT NULL AS has_definition, source_count,
            coalesce(regexp_matches(word_category, '(^|;)(noun|adj|adjective)(;|$)'), false) AS descriptive_pos,
            coalesce(regexp_matches(flags, '(^|;)(offensive|vulgar|derogatory|pejorative|slur|offensive slang|obscene)(;|$)'), false) AS adverse_tag,
            coalesce(regexp_matches(flags, '(^|;)proper name(;|$)'), false) AS proper_name,
            coalesce(regexp_matches(flags, '(^|;)inflected form(;|$)'), false) AS inflected_form,
            coalesce(regexp_matches(flags, '(^|;)historical usage(;|$)'), false) AS historical_usage,
            content_rating, cultural_scope,
            lower(coalesce(topics, '') || ';' || coalesce(word_category, '')) AS semantics,
            lower(coalesce(word_definition, '')) AS gloss
        FROM eligible_words
      ), topics AS (
        SELECT *,
          regexp_matches(semantics, '(^|;)(software|electronics|robotics|cybersecurity|informatics|telecommunications)(;|$)')
             OR regexp_matches(gloss,'(computer (program|network|memory)|computer programming|electronic circuits?|software |computer hardware|network protocol|semiconductor|transistor|optical signal)')
             OR regexp_matches(base_word, 'microchip|algorithm|cryptogra|compiler|silicon|automati|techni|machinelearning|hardware|software|firmware|robot|quantum|semiconduct|transistor|photonic|sensor|vector|network|digital|telemetr|cyber|bitwise|cadence|optoelectr|microwave|acoustic|programmatic') AS tech,
          regexp_matches(semantics || ' ' || gloss, 'artificial intelligence|(^|[ ;])machine.learning|neural network|natural language processing|reinforcement learning')
             OR regexp_matches(base_word, 'generative|embedding|neural|cogniti|inferen[ct]|reasoning|neuro|machinelearning|tensor|predicti|percept|semantic|heuristic|automation|transformer|outpaint|inpaint|denois|backpropag|differentiab|interpolat|symbolicreason') AS ai,
          regexp_matches(semantics, '(^|;)(geometry|algebra|statistics|physics|chemistry|astronomy|optics|quantum mechanics|mineralogy|crystallography|linear algebra|number theory)(;|$)')
             OR regexp_matches(semantics,'(^|;)mathematics(;|$)') AND NOT regexp_matches(semantics,'(^|;)(computing|engineering)(;|$)')
             OR regexp_matches(gloss,'chemical compound|in mathematics|point on a curve|electromagnetic radiation|optical phenomenon|in physics|genetically modified|molecular structure|molecular orbital')
             OR regexp_matches(base_word, 'genomic|vector|tensor|quantum|topolog|neutron|photon|boson|electron|spectr|crystal|isotop|molecul|polymer|azeotrop|axiom|lepton|quasar|nebula|cosmic|metric|fractal|theorem|geodes|orbital|tangent|scalar|baryon|lattice|gradient|doppler|zeolit|chromato|polyhed|cubical|sphere|nucleat|supersonic|sublinear|hyperbol|eigen|bifurcation|elliptic|calculus|axiomatic|magneto|thermodynam') AS science,
          regexp_matches(semantics, 'cybersecurity|security term|cryptog|telecommunication')
             OR regexp_matches(base_word, 'crypt|secure|cipher|firewall|sentin|defen|shield|authen|fortif|telemet|infra|network') AS infrastructure,
          regexp_matches(semantics, 'business|finance|econom|market|law|commerce|management')
             OR regexp_matches(base_word, 'venture|market|capital|commerce|nexus|growth|portfol|synergy|enterprise') AS business,
          adverse_tag OR coalesce(content_rating IN ('R','X','NC-17'),false) AS explicit_negative,
          regexp_matches(base_word, '^(malware|fraud|mortuary|murder|torture|atrocit|genocid|suicid|calamit|poison|contagio|death|disease|disaster|dysfunc|corrupt|addict|unable|inability|incompet|unfit|defect|failur|fatal|unreliab|insecure|illegal|rubout|unusab|dissatisf|unprofit|neglect|regret|warfare)') AS negative_stem
        FROM linguistic
      )
      SELECT word_id, stem_length, lexical_trust, lexical_single_word, tech, ai, science, infrastructure, business,
        regexp_matches(semantics,'biomed|biology|medicine') AS biomedical_context,
        CASE WHEN explicit_negative THEN 'Potentially offensive or adult sense in lexical source'
             WHEN negative_stem THEN 'Potentially adverse English association' END AS negative_connotations,
        CASE WHEN explicit_negative THEN 5 WHEN negative_stem THEN 20 ELSE 70 END AS negative_score,
        clamp_score(28 + 16*lexical_single_word::INT + 11*has_definition::INT + 9*cmu_pronunciation::INT
                + least(12,source_count*3) + 0.17*coalesce(frequency_signal,42) - 16*(lexical_trust=0)::INT
                - 10*proper_name::INT - 9*inflected_form::INT - 15*contains_digits::INT) AS stem_brandability,
        clamp_score(28 + 0.49*coalesce(frequency_signal,40) + 12*lexical_single_word::INT + 9*descriptive_pos::INT
                - 9*proper_name::INT - 8*historical_usage::INT - greatest(0,stem_length-10)*2.25) AS stem_memorability,
        clamp_score(CASE WHEN cmu_pronunciation THEN 94 ELSE 84-83*abs(vowel_ratio-0.43)-30*difficult_cluster::INT END
                - 15*contains_digits::INT - 9*(NOT lexical_single_word)::INT) AS pronounceability_score,
        clamp_score(91 - greatest(0,stem_length-7)*3 - 9*difficult_cluster::INT - 18*contains_digits::INT
                - 7*historical_usage::INT - 10*inflected_form::INT) AS spelling_score,
        frequency_signal AS frequency_score,
        CASE WHEN has_definition THEN CASE WHEN inflected_form THEN 58 ELSE 86 END WHEN lexical_trust>=2 THEN 58 END AS meaning_score,
        clamp_score(72+9*descriptive_pos::INT-12*proper_name::INT-9*inflected_form::INT-17*contains_digits::INT
                - 26*explicit_negative::INT - 14*negative_stem::INT) AS professional_score,
        CASE WHEN tech THEN 94 WHEN ai THEN 88 WHEN infrastructure THEN 84 WHEN science THEN 72 WHEN business THEN 52 ELSE 35 END AS technology_score,
        CASE WHEN ai THEN 96 WHEN tech AND science THEN 81 WHEN tech THEN 69 WHEN science THEN 61 ELSE 31 END AS artificial_intelligence_score,
        CASE WHEN science THEN 96 WHEN tech THEN 67 WHEN business THEN 52 ELSE 36 END AS science_score,
        clamp_score(55+12*lexical_single_word::INT+10*(tech OR ai OR science OR business OR infrastructure)::INT
             + 8*descriptive_pos::INT-11*proper_name::INT-10*inflected_form::INT-17*explicit_negative::INT) AS commercial_score,
        clamp_score(78-0.38*abs(coalesce(frequency_signal,45)-49)+9*(science OR ai OR tech)::INT
             - 15*(lexical_trust=0)::INT - 9*proper_name::INT) AS distinctiveness_score,
        clamp_score(65+9*lexical_single_word::INT+7*cmu_pronunciation::INT-19*contains_digits::INT
             - 11*difficult_cluster::INT+coalesce((cultural_scope-3)*2,0)) AS international_score
      FROM topics""")
    db.execute("""CREATE OR REPLACE TABLE exact_mark_summary AS
      SELECT label, sum(case_count)::UBIGINT AS exact_us_mark_hits,
             sum(case_count) FILTER (WHERE status<>'closed_in_snapshot')::UBIGINT AS nonclosed_us_mark_hits,
             min(example_serial) FILTER (WHERE status<>'closed_in_snapshot') AS example_us_serial
      FROM us_word_marks GROUP BY label""")

    db.execute(f"""CREATE OR REPLACE VIEW label_quality AS
      SELECT l.*, v.prefix, v.suffix, s.* EXCLUDE(word_id),
        CASE WHEN l.is_valid THEN coalesce(p.com_status,pd.com_default) ELSE 'INVALID' END AS com_availability,
        CASE WHEN l.is_valid THEN coalesce(p.ai_status,pd.ai_default) ELSE 'INVALID' END AS ai_availability,
        contains(l.label,'-') AS hyphenated,
        clamp_score(stem_brandability - greatest(0,l.label_length::INTEGER-10)*1.6 - 6*contains(l.label,'-')::INT
           - 5*(length(v.suffix)>5)::INT + 4*(v.prefix='' AND v.suffix='' AND s.lexical_single_word)::INT) AS brandability_score,
        clamp_score(stem_memorability - greatest(0,l.label_length::INTEGER-s.stem_length-4)*2.3
            - 5*contains(l.label,'-')::INT) AS memorability_score,
        clamp_score(100 - greatest(0,l.label_length::INTEGER-6)*5) AS length_score,
        CASE WHEN contains(l.label,'-') THEN 62 ELSE 97 END AS hyphen_score,
        CASE WHEN coalesce(m.nonclosed_us_mark_hits,0)>0 THEN 'EXACT_US_MARK_HIT'
             WHEN coalesce(c.company_hit,false) THEN 'EXACT_LISTED_NAME_HIT'
             WHEN coalesce(m.exact_us_mark_hits,0)>0 THEN 'HISTORICAL_US_MARK_HIT'
             WHEN (SELECT count(*) FROM us_word_marks)>0 THEN 'NO_EXACT_US_HIT_IN_SNAPSHOT'
             ELSE 'US_MARK_SCREEN_NOT_RUN' END AS trademark_risk,
        CASE WHEN coalesce(m.nonclosed_us_mark_hits,0)>0 THEN 18 WHEN coalesce(c.company_hit,false) THEN 26
             WHEN coalesce(m.exact_us_mark_hits,0)>0 THEN 45 ELSE 65 END AS trademark_score,
        m.exact_us_mark_hits, m.nonclosed_us_mark_hits, m.example_us_serial, c.company_hit,
        concat_ws('; ', CASE WHEN ai OR tech AND science OR replace(v.suffix,'-','') IN ('lab','labs') THEN 'AI laboratories' END,
           CASE WHEN science THEN 'Scientific research' END, CASE WHEN tech OR ai THEN 'Software' END,
           CASE WHEN infrastructure THEN 'Infrastructure and cybersecurity' END,
           CASE WHEN science AND s.biomedical_context THEN 'Biotechnology' END,
           CASE WHEN business THEN 'Financial technology and business services' END,
           CASE WHEN length(v.suffix)>5 AND (tech OR business OR science) THEN 'Technology conglomerates' END,
           CASE WHEN NOT (tech OR ai OR science OR infrastructure OR business) THEN 'General commercial' END) AS potential_industries
      FROM labels l JOIN variants v USING(variant_id) JOIN word_scores s USING(word_id)
      LEFT JOIN pair_facts p USING(label) CROSS JOIN pair_defaults pd
      LEFT JOIN conflict_summary c ON c.label=l.label
      LEFT JOIN exact_mark_summary m ON m.label=CASE WHEN contains(l.label,'-') THEN replace(l.label,'-','') ELSE l.label END""")
    db.execute(f"""CREATE OR REPLACE VIEW candidate_components AS
      WITH row_evidence AS (
        SELECT q.*, e.extension, q.label || '.' || e.extension AS domain,
               d.local_sources, d.zone_hit, d.recent_observation, d.historical_observation,
               d.verification_issue, d.failed, d.inconclusive, d.unavailable, d.evidence_notes, d.live_providers,
               d.quote_timestamp, d.registrar, d.minimum_years AS minimum_registration_years,
               d.premium AS premium_domain,
               CASE WHEN d.currency='USD' THEN d.registration_price END AS registration_price_usd,
               CASE WHEN d.currency='USD' THEN d.renewal_price END AS renewal_price_usd,
               CASE WHEN d.currency='USD' THEN d.initial_term_price END AS initial_term_price_usd,
               CASE WHEN NOT q.is_valid THEN 'INVALID' WHEN d.availability_status IS NOT NULL THEN d.availability_status
                    WHEN e.datasets>0 THEN 'POTENTIALLY_AVAILABLE' ELSE 'UNKNOWN' END AS availability_status,
               CASE WHEN NOT q.is_valid THEN 'label validation' WHEN d.verification_method IS NOT NULL THEN d.verification_method
                    WHEN e.datasets>0 THEN 'bulk nonmatch' END AS verification_method,
               CASE WHEN q.is_valid THEN coalesce(d.verification_timestamp,
                    CASE WHEN d.label IS NULL THEN e.last_snapshot END) END AS verification_timestamp,
               CASE WHEN q.is_valid THEN coalesce(d.verification_confidence,
                    CASE WHEN e.datasets>0 AND d.label IS NULL THEN 'LOW' END) END AS verification_confidence,
               q.com_availability IN {OPEN} AND q.ai_availability IN {OPEN} AS both_extensions_available
        FROM label_quality q CROSS JOIN coverage_status e LEFT JOIN domain_facts d ON d.label=q.label AND d.extension=e.extension
      )
      SELECT *, CASE availability_status WHEN 'CONFIRMED_AVAILABLE' THEN 100 WHEN 'PREMIUM_AVAILABLE' THEN 74
                    WHEN 'POTENTIALLY_AVAILABLE' THEN CASE WHEN verification_confidence='MEDIUM' THEN 60 ELSE 48 END
                    WHEN 'UNKNOWN' THEN CASE WHEN coalesce(unavailable,false) THEN 1 WHEN coalesce(recent_observation,false) OR coalesce(historical_observation,false) THEN 12 ELSE 29 END
                    WHEN 'VERIFICATION_FAILED' THEN 22 ELSE 0 END AS availability_score,
           CASE WHEN both_extensions_available THEN 100
                WHEN com_availability IN ('REGISTERED','RESERVED','INVALID') OR ai_availability IN ('REGISTERED','RESERVED','INVALID') THEN 0
                WHEN com_availability IN {OPEN} OR ai_availability IN {OPEN} THEN 62
                WHEN com_availability='POTENTIALLY_AVAILABLE' AND ai_availability='POTENTIALLY_AVAILABLE' THEN 45 ELSE 24 END AS dual_extension_score,
           CASE WHEN registration_price_usd IS NOT NULL THEN clamp_score(110 - 18*log10(registration_price_usd+1)) END AS registration_cost_score,
           CASE WHEN renewal_price_usd IS NOT NULL THEN clamp_score(110 - 20*log10(renewal_price_usd+1)) END AS renewal_cost_score
      FROM row_evidence""")
    weighted = " + ".join(f"{float(weight)}*coalesce({name}_score,50)" for name, weight in weights.items() if weight)
    db.execute(f"""CREATE OR REPLACE VIEW score_inventory AS
        SELECT *, CASE WHEN is_valid THEN round(clamp_score(({weighted})/{float(sum(weights.values()))}),2) END AS overall_score
        FROM candidate_components""")
    score_columns = ", ".join(f"s.{name}_score::DECIMAL(5,2) AS {name}_score" for name in (*COMPONENTS, "overall"))
    db.execute(f"""CREATE OR REPLACE VIEW all_candidates AS
      SELECT w.base_word, w.original_word, w.dictionary_sources, left(w.word_definition, 300) AS word_definition,
          w.definition_source, w.word_category, w.word_frequency, w.vocabulary_familiarity, w.subtitle_count,
          s.domain, s.label, s.extension, s.prefix, s.suffix, s.hyphenated, s.label_length AS character_count,
          s.lexical_single_word, s.lexical_trust, s.derivation_count, s.availability_status, s.verification_method,
          s.verification_timestamp, s.verification_confidence, s.com_availability, s.ai_availability, s.both_extensions_available,
          s.registrar, s.quote_timestamp, s.registration_price_usd, s.renewal_price_usd, s.minimum_registration_years,
          s.initial_term_price_usd, s.premium_domain, {score_columns},
          s.potential_industries, s.trademark_risk, s.exact_us_mark_hits, s.nonclosed_us_mark_hits, s.example_us_serial,
          s.negative_connotations, s.local_sources, s.live_providers, s.verification_issue, s.unavailable AS explicit_unavailable,
          nullif(concat_ws('; ', CASE WHEN NOT s.is_valid THEN 'Invalid DNS label length or syntax' END,
             CASE WHEN s.lexical_trust=0 THEN 'Corpus-only token' END, nullif(s.evidence_notes,'')), '') AS notes
      FROM score_inventory s JOIN words w USING(word_id)""")
