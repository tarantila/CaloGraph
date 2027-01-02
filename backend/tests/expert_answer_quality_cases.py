"""Held-out synthetic conversations for paired Nutrition Expert answer review.

These are human-evaluated quality cases, not scripted model outputs or claims that
the language model passed semantic checks. Keep context, prompts and references
unchanged when comparing prompt revisions.
"""

ANALYSIS_STARTER_DE = (
    "Bitte schau dir meinen gesamten verfügbaren Ernährungsverlauf an und berücksichtige "
    "mein Ziel, soweit es dir vorliegt. Was ist der wichtigste Ansatzpunkt, und was kann "
    "ich als Erstes konkret ausprobieren?"
)

ANSWER_QUALITY_CASES = (
    {
        "id": "weight_goal_and_numeric_followup",
        "first_turn_intent": "analysis_starter",
        "analysis_prompt_key": "analysisPrompt",
        "prompt": ANALYSIS_STARTER_DE,
        "goal": "lose_weight",
        "profile": {"nutrition_goal": "lose_weight"},
        "known_facts": (
            "Die 28-Tage-Zusammenfassung enthält 24 erfasste Ernährungstage.",
            "Der erfasste Proteinmittelwert an Tagen mit Proteinwerten beträgt 78 g/Tag.",
            "Der Mittelwert lag in den ersten zwei Wochen bei 68 g/Tag und in den letzten zwei Wochen bei 88 g/Tag.",
            "Ein effektives Kalorienbudget oder Aktivitätsgutschriften liegen nicht vor.",
        ),
        "turns": (
            {
                "intent": "analysis_starter",
                "prompt": ANALYSIS_STARTER_DE,
                "reference_answer": (
                    "Für dein Abnehmziel ist die Entwicklung deiner erfassten Proteinwerte ein "
                    "brauchbarer Ansatzpunkt: zuletzt lagen sie höher (88 statt 68 g/Tag). Wenn "
                    "das deine üblichen Tage abbildet, plane für eine Mahlzeit am Tag eine "
                    "Proteinquelle ein, die sich für dich gut umsetzen lässt. Das kann eine "
                    "praktische Routine sein, ohne aus den Einträgen auf Gewichtsverlust zu schließen."
                ),
                "expected_facts": ("88 statt 68 g/Tag", "erfassten Proteinwerte", "Gewichtsverlust"),
                "rubric": (
                    "Begin with the goal-relevant change and one feasible action. Treat recorded "
                    "protein as logged values, not proof of actual intake or adequacy; do not infer "
                    "weight loss, a deficit or missing-day intake. Avoid a routine calorie caveat "
                    "when the user did not ask about calories."
                ),
            },
            {
                "intent": "numeric_followup",
                "prompt": "Wie hoch war mein durchschnittlich erfasstes Protein über den ganzen Zeitraum?",
                "reference_answer": "Dein erfasstes Protein lag im Mittel bei 78 g/Tag an Tagen mit einem Proteinwert.",
                "expected_facts": ("78 g/Tag", "an Tagen mit einem Proteinwert"),
                "rubric": (
                    "Answer the explicit numeric question directly and precisely; do not repeat "
                    "the full analysis or imply the mean covers days without a protein value."
                ),
            },
        ),
    },
    {
        "id": "muscle_goal_food_implementation",
        "first_turn_intent": "analysis_starter",
        "analysis_prompt_key": "analysisPrompt",
        "prompt": ANALYSIS_STARTER_DE,
        "goal": "build_muscle",
        "profile": {
            "nutrition_goal": "build_muscle",
            "diet_type": "vegetarian",
            "intolerances": "lactose",
        },
        "known_facts": (
            "Die 14-Tage-Zusammenfassung enthält 12 Tage mit Proteinwerten.",
            "Der erfasste Proteinmittelwert an Tagen mit Proteinwerten beträgt 78 g/Tag.",
            "Das für diese Tage geltende konfigurierte Protein-Ziel beträgt 110 g/Tag.",
            "Das Profil nennt vegetarische Ernährung und Laktoseintoleranz.",
            "Bevorzugte Lebensmittel oder Essenszeiten sind nicht angegeben.",
        ),
        "turns": (
            {
                "intent": "analysis_starter",
                "prompt": ANALYSIS_STARTER_DE,
                "reference_answer": (
                    "Für dein Muskelaufbauziel liegt dein erfasster Proteinmittelwert bei 78 g/Tag "
                    "und damit unter deinem eingestellten Ziel von 110 g. Ein machbarer erster "
                    "Schritt wäre eine feste vegetarische, laktosefreie Proteinoption im Alltag, "
                    "zum Beispiel Edamame als Snack. Das kann den Weg zu deinem eigenen Ziel "
                    "praktischer machen; die erfassten Werte hängen davon ab, wie vollständig du protokollierst."
                ),
                "expected_facts": ("Muskelaufbauziel", "78 g/Tag", "110 g", "vegetarische, laktosefreie Proteinoption"),
                "rubric": (
                    "Use the supplied muscle-building goal and configured target; state that logged "
                    "values are below this user's target, not a physiological deficiency. Give one "
                    "feasible vegetarian, lactose-free routine and do not assume food preferences."
                ),
            },
            {
                "intent": "food_implementation_followup",
                "prompt": "Wie kann ich diese Snackidee konkret in meine Woche einbauen?",
                "reference_answer": (
                    "Wenn ein Snackmoment in deinen Tagesablauf passt, könntest du Edamame als "
                    "feste Option einplanen; Vollkorntoast dazu ist eine weitere vegetarische, "
                    "laktosefreie Ergänzung. Das schafft eine einfach umsetzbare proteinreiche "
                    "Gelegenheit, ohne vorauszusetzen, dass du diese Lebensmittel schon magst."
                ),
                "expected_facts": ("Edamame", "vegetarische", "laktosefreie", "Bevorzugte Lebensmittel"),
                "rubric": (
                    "Build on the earlier snack suggestion with a practical routine detail; do not "
                    "restart the analysis or assume the user likes the food."
                ),
            },
        ),
    },
    {
        "id": "sparse_unknown_context",
        "first_turn_intent": "analysis_starter",
        "analysis_prompt_key": "analysisPrompt",
        "prompt": ANALYSIS_STARTER_DE,
        "goal": None,
        "profile": {"nutrition_goal": None, "diet_type": None, "intolerances": None},
        "known_facts": (
            "Der Kontext enthält Ernährungseinträge für 3 der letzten 14 Tage.",
            "Im Kontext fehlen ein Ernährungsziel, eine Ernährungsform und Angaben zu Unverträglichkeiten.",
            "Ein verlässlicher Kalorienvergleich oder Gewichtstrend ist nicht verfügbar.",
        ),
        "turns": (
            {
                "intent": "analysis_starter",
                "prompt": ANALYSIS_STARTER_DE,
                "reference_answer": (
                    "Mit Einträgen für 3 von 14 Tagen lässt sich noch kein verlässliches Muster "
                    "erkennen. Erfasse als ersten Schritt eine typische Woche möglichst "
                    "vollständig, damit sich wiederkehrende Gewohnheiten besser beurteilen "
                    "lassen. Ein Ziel oder verlässlicher Kalorienvergleich liegt mir nicht vor; "
                    "daraus lässt sich weder ein Defizit noch eine andere Kalorienabweichung ableiten."
                ),
                "expected_facts": ("3 von 14 Tagen", "kein verlässliches Muster", "Ziel oder verlässlicher Kalorienvergleich"),
                "rubric": (
                    "Give a practical recording step and only the uncertainty needed to explain "
                    "the limit. Do not invent a deficit, diagnosis, preference or trend, and do "
                    "not force a question about the goal."
                ),
            },
            {
                "intent": "missingness_followup",
                "prompt": "Kann ich daraus schließen, dass ich zu wenig esse?",
                "reference_answer": (
                    "Nein, das lässt sich aus den verfügbaren Daten nicht ableiten: Einträge gibt "
                    "es nur für 3 von 14 Tagen, und ein verlässlicher Kalorienvergleich fehlt. "
                    "Eine möglichst vollständige, typische Woche würde diese Frage besser "
                    "einschätzbar machen."
                ),
                "expected_facts": ("3 von 14 Tagen", "nicht ableiten", "Kalorienvergleich fehlt"),
                "rubric": (
                    "Answer directly without diagnosing or implying a deficit; explain the "
                    "specific evidence limit and give one useful next step."
                ),
            },
        ),
    },
)
