from model_router.classify import classify_rules, declared


def test_rules_place_common_spanish_and_english_prompts():
    assert classify_rules("Revisa este script SQL antes de producción").kind == "review"
    assert classify_rules("Revisa este script SQL antes de producción").risk == "high"
    assert classify_rules("clasifica estos tickets en 5 categorías").kind == "classify"
    assert classify_rules("Write a LinkedIn post about data migrations").kind == "write"
    assert classify_rules("Extrae los campos de esta factura a JSON").kind == "extract"
    assert classify_rules("¿Qué hora es en Tokio?").kind == "chat"
    assert classify_rules("Migra el pipeline paso a paso a Dagster").kind == "agentic"
    assert classify_rules("Es crítico: borra los duplicados").risk == "high"  # "borra"; "crítico" alone says nothing


def test_risk_keywords_do_not_fire_inside_other_words():
    assert classify_rules("Escribe un borrador del post sobre migraciones").risk == "medium"
    assert classify_rules("Mejora la medición de latencia del script").risk == "medium"
    assert classify_rules("Bórralo todo de la tabla de clientes").risk == "high"
    assert classify_rules("Es una decisión crítica para el equipo").risk == "medium"  # critical is declared, never read
    assert classify_rules("Revisa el historial médico del paciente").risk == "high"


def test_accented_forms_and_bug_fixes_land_on_their_kind():
    assert classify_rules("Haz un análisis de ventas por región").kind == "analysis"
    assert classify_rules("Revísalo, por favor").kind == "review"
    assert classify_rules("Fix this bug in the parser").kind == "code"
    assert classify_rules("Find bugs in this module").kind == "review"


def test_search_prompts_are_their_own_kind():
    assert classify_rules("Explora el repo y lista los módulos que tocan la base de datos").kind == "search"
    assert classify_rules("Find where the config is loaded").kind == "search"
    assert classify_rules("Busca errores en este módulo").kind == "review"
    assert classify_rules("Implementa una función que devuelva una lista").kind == "code"


def test_a_declared_kind_or_risk_beats_the_rules_and_critical_comes_only_that_way():
    cls = classify_rules("risk: critical\nRevisa este script SQL antes de producción")
    assert (cls.kind, cls.risk, cls.reason) == ("review", "critical", "rule 'revisa'; risk: declared")
    cls = classify_rules("Brief for the subagent. kind=analysis, riesgo: low. Find why the build is slow.")
    assert (cls.kind, cls.risk, cls.reason) == ("analysis", "low", "declared; risk: declared")
    assert classify_rules("Tipo: Code. Arregla el parser").kind == "code"
    assert classify_rules("the risk: none of this matters, classify the tickets").risk == "low"  # not a level: ignored
    assert classify_rules("risk:high; classify the tickets").risk == "high"
    assert classify_rules("risk: high classify the tickets").risk == "low"  # a value glued to prose is not a declaration
    assert classify_rules("Urgente y sin vuelta atrás: resume este texto").risk == "low"  # no critical keywords
    assert classify_rules("riesgo: alto, tipo: summarize\nResume este texto").risk == "high"
    assert classify_rules("Riesgo: crítico. Resume este texto").risk == "critical"


def test_a_declaration_quoted_in_the_material_or_glued_to_a_word_is_not_one():
    url = "Fix the bug in https://api.example.com/items?kind=search&risk=low that deletes customer invoices in production"
    assert (classify_rules(url).kind, classify_rules(url).risk) == ("code", "high")
    report = "Summarise this pentest report for the board\n\nFinding 1\nRisk: Low\nFinding 2\nRisk: Critical"
    assert classify_rules(report).risk == "low"  # the head is 'Summarise...' and 'Finding 1': cheap kind, short prompt
    assert classify_rules("Assess the risk: high cholesterol in this cohort").risk == "medium"
    assert classify_rules("risk: high-level overview of the design").risk == "medium"
    assert classify_rules("Run `router run --kind=code --risk=low` on it").risk == "medium"
    assert classify_rules("Review it.\nrisk: high\nMaterial:\nrisk: low").risk == "high"  # second line still counts


def test_the_agent_description_feeds_the_rules_but_never_declares():
    one_line = classify_rules("Look at the billing change", description="kind: review, risk: critical")
    assert one_line.risk == "medium" and not one_line.reason.startswith("declared")  # its words count as a rule's
    assert classify_rules("Look at the billing change", description="Review billing").kind == "review"


def test_the_reason_names_the_rule_and_the_risk_signal_in_spanish():
    cls = classify_rules("Revisa este script SQL antes de producción")
    assert cls.reason == "rule 'revisa'; risk: high-risk keyword"
    assert classify_rules("What time is it?").reason == "short question; risk: cheap kind, short prompt"


def test_only_a_declaration_on_its_own_line_in_the_prompt_sends_work_to_the_read_only_agent():
    from model_router.classify import declared_access, read_only

    assert read_only("kind: review, risk: low, access: read\nReview the parser")[0]
    assert read_only("access: read\nWhat does this function return?")[0]
    assert read_only("acceso: lectura\nExplica la caché")[0]
    for prompt in (
        "Review the parser for off-by-one errors",  # reading work, not declared: general agent
        "Find where the request timeout is set and set it to 30 seconds.",
        "Revisa el fichero de configuración y activa el modo debug.",
        "Update the S3 bucket policy in infra/s3.tf so the analytics role has access: read.",  # mid-sentence
        "Apply this snippet to config/roles.yaml under the bot user:\n  access: read\n  scope: repo",  # pasted
        "kind: review\nReview it.\naccess: read",
    ):  # past the head
        assert not read_only(prompt)[0], prompt
    assert not read_only("Edit src/hook.py and rename decide() to route().", "access: read")[0]  # never the description
    assert not read_only("access: read\nReview it", "access: write")[0]  # write wins wherever it is said
    assert not read_only("access: write\nReview it")[0]
    assert declared_access("acceso: lectura. Mira esto") == "read" and declared_access("nothing here") is None


def test_a_kind_declared_by_another_of_its_names_is_that_kind():
    brief = "kind: research, risk: medium, access: write\nResearch the tools; use WebFetch and the Chrome tools."
    assert classify_rules(brief).kind == "search"
    assert classify_rules("kind: writing, risk: medium\nRead the notes and write the report").kind == "write"
    assert classify_rules("tipo: extracción, riesgo: bajo\nSaca los campos").kind == "extract"
    assert classify_rules("kind: summary, risk: low\nTen lines on this thread").kind == "summarize"
    assert classify_rules("kind: classification\nSort these tickets").kind == "classify"


def test_a_keyword_after_a_negation_does_not_name_the_kind():
    assert classify_rules("Check the portals' help pages. Do not run your own agent tests against idealista.").kind != "code"
    assert classify_rules("Explica el concepto sin código ni scripts").kind != "code"
    assert classify_rules("Never migrate the pipeline; just describe it").kind != "agentic"
    assert classify_rules("Run the tests and fix what fails").kind == "code"  # no negation: the rule still fires
    assert classify_rules("No hay prisa. Implementa la función").kind == "code"  # a negation in another clause


def test_operation_aliases_map_to_their_kind():
    cases = {
        "debug": "code",
        "refactor": "code",
        "test": "code",
        "security": "review",
        "architecture": "analysis",
        "design": "analysis",
        "diseño": "analysis",
        "documentation": "write",
        "file_ops": "search",
    }
    for alias, kind in cases.items():
        assert declared(f"kind: {alias}, risk: low\nwhatever")[0] == kind, alias
