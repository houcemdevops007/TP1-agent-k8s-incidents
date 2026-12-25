"""TP2 dans l'agent — le modèle enquête lui-même avec les outils MCP avant de conclure. Désactivé par défaut."""
import asyncio
import json
import re
import time
import uuid

from . import config, llm
from .optim import actif, allegement, boucle, gardes, mesures, routage

# Les bibliothèques du TP2 (langgraph, langchain, mcp) sont importées dans les fonctions :
# tant que le module est désactivé, l'agent du TP1 ne les charge pas.

METHODE = """Tu es un ingénieur SRE d'astreinte. Une alerte vient de se déclencher sur un cluster Kubernetes.
Tu ne connais que l'alerte : va chercher les faits avec tes outils, en lecture seule.
1. CONSTATER : décris l'objet de l'alerte. Un pod : decrire_pod. Un autre type (Service, Node, PersistentVolumeClaim, Deployment,
   Job, CronJob, Certificat) : decrire_objet, qui rassemble déjà ce qu'il faut comparer.
2. PROUVER, selon ce que tu constates. Demande les outils utiles ensemble, dans le même tour :
   - image introuvable (ImagePullBackOff, ErrImagePull) → l'historique du Deployment (révisions ou ReplicaSets) : quelle version
     fonctionnait avant ? Ne cite jamais une version que tu n'as pas lue ;
   - OOMKilled → la mémoire du conteneur (limite, commande lancée, pic mesuré) ET ses logs : de combien a-t-il vraiment besoin ?
   - conteneur qui plante (Error, CrashLoopBackOff) → les logs du conteneur arrêté, puis l'historique si une version vient de changer ;
   - pod Pending → les événements, puis l'objet en cause : volume, quota, nœud ;
   - Service sans pod prêt → compare son sélecteur aux labels des pods : quelle lettre ou quel label diffère ?
   - mise à jour bloquée → le message d'erreur des ReplicaSets, puis le quota : combien d'utilisé, combien d'autorisé ?
   - tâche en échec → le code de sortie et les logs de sa dernière exécution.
3. CONCLURE dès que la cause est prouvée. N'appelle pas deux fois le même outil avec les mêmes arguments.
   Réponds alors sans appeler d'outil, EN FRANÇAIS, en trois phrases : la cause, la preuve, et la valeur utile pour corriger
   (version précédente, mémoire nécessaire…) avec le fait dont elle vient.
   Ta réponse commence par « CONCLUSION : » et ne contient pas ta réflexion."""

TEXTE_MAX = 3000      # caractères gardés par résultat d'outil
TOTAL_MAX = 12000     # et pour toute l'enquête, dans le message du diagnostic


def modele(r: dict):
    """Le même moteur que le diagnostic (page Paramètres), dans une version qui sait demander des outils."""
    r = {**r, "modele": routage.modele(r["modele"])}
    if r["llm_api"] == "openai":
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=r["modele"], temperature=float(r["temperature"]), base_url=f"{r['llm_url'].rstrip('/')}/v1",
                          api_key=config.secret("llm_cle") or "aucune", timeout=config.OLLAMA_TIMEOUT_S, max_retries=1,
                          include_response_headers=True,        # le coût annoncé par la passerelle (TP7)
                          use_responses_api=False,      # la même API que le diagnostic, comprise par tous les moteurs
                          **llm.options_raisonnement(r["modele"]))
    from langchain_ollama import ChatOllama
    return ChatOllama(model=r["modele"], temperature=float(r["temperature"]), base_url=r["llm_url"], num_ctx=8192,
                      client_kwargs={"timeout": config.OLLAMA_TIMEOUT_S})


def recuperer_appels(message, noms: set[str]):
    """Certains modèles écrivent l'appel d'outil en texte, {"name": …, "arguments": …} : on en refait un vrai appel."""
    from langchain_core.messages import AIMessage
    texte, appels, i = texte_de(message.content), [], 0
    while not message.tool_calls and (i := texte.find("{", i)) != -1:
        try:
            objet, fin = json.JSONDecoder(strict=False).raw_decode(texte[i:])
        except json.JSONDecodeError:
            i += 1
            continue
        if objet.get("name") in noms and isinstance(objet.get("arguments"), dict):
            appels.append({"name": objet["name"], "args": objet["arguments"], "id": f"texte-{uuid.uuid4().hex[:8]}"})
        i += fin
    return AIMessage("", tool_calls=appels) if appels else message


def methode(r: dict) -> str:
    """La démarche, plus les consignes de l'équipe (page « Agent et prompt ») : elles guident aussi le choix des outils."""
    consignes = str(r.get("consignes") or "").strip()
    return METHODE + (f"\n\nCONSIGNES DE L'ÉQUIPE (à suivre pendant l'enquête) :\n{consignes}" if consignes else "")


# Les vérifications qu'un ingénieur ne saute pas : (ce que le pod montre, outils qui répondent, trace d'un appel, ce qui manque)
VERIFICATIONS = [
    ("ImagePullBackOff|ErrImagePull", {"historique_deployment", "resources_list"}, "historique|ReplicaSet",
     "l'historique du Deployment, pour connaître la dernière version qui fonctionnait"),
    ("OOMKilled", {"memoire_pod"}, "memoire_pod", "la mémoire du conteneur : limite, commande lancée, pic mesuré"),
    ("OOMKilled|CrashLoopBackOff", {"logs_pod", "pods_log"}, "logs_pod|pods_log", "les logs du conteneur qui s'est arrêté"),
    ("unbound immediate PersistentVolumeClaims|persistentvolumeclaim .* not found|FailedMount",
     {"decrire_objet", "lire_ressource", "resources_get"}, "PersistentVolumeClaim",
     "le PersistentVolumeClaim du pod : son état, ses événements et sa StorageClass, pour dire POURQUOI le volume n'est pas prêt"),
]


def verifications_oubliees(messages: list, noms: set[str]) -> list[str]:
    """Ce que le modèle aurait dû vérifier avant de conclure, si un outil du serveur MCP le permet."""
    lu = "\n".join(texte_de(m.content) for m in messages if m.type == "tool")
    if VERIFICATIONS and not lu and (constater := sorted(n for n in noms if n.startswith("decrire_"))):
        return [f"l'état de l'objet en alerte : tu n'as encore consulté AUCUN outil ({' ou '.join(constater)})"]
    demandes = "\n".join(f"{a['name']} {a['args']}" for m in messages for a in getattr(m, "tool_calls", None) or [])
    return [manque for constat, outils, appel, manque in VERIFICATIONS
            if re.search(constat, lu) and noms & outils and not re.search(appel, demandes)]


def _a_lire(messages: list) -> list:
    """Ce que le modèle relit à chaque tour : les résultats d'outils nettoyés et allégés (TP7). La conversation d'origine n'est pas modifiée."""
    if not (actif("gardes") or actif("compression")):
        return messages

    def alleger(m):
        if m.type != "tool":
            return m
        texte = texte_de(m.content)
        if actif("gardes"):
            texte = gardes.nettoyer(texte)[0]
        return m.model_copy(update={"content": allegement.resultat_outil(texte) if actif("compression") else texte})
    return [alleger(m) for m in messages]


def construire_graphe(moteur, outils):
    """La boucle ReAct : START → modele ⇄ outils → END."""
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.prebuilt import ToolNode
    llm_outille, noms, garde = moteur.bind_tools(outils), {t.name for t in outils}, boucle.Garde()

    async def demander(messages: list):
        if actif("boucle"):
            garde.verifier()
        reponse = await llm_outille.ainvoke(_a_lire(messages))
        garde.compter(reponse)
        return recuperer_appels(reponse, noms)

    async def appeler_modele(etat: MessagesState) -> dict:
        reponse = await demander(etat["messages"])
        if actif("boucle") and garde.deja_faits(reponse, etat["messages"]):
            mesures.compter("appel_repete")
            reponse = await demander([*etat["messages"], HumanMessage("Tu as déjà ces réponses plus haut. Appelle un AUTRE outil, ou conclus.")])
            if garde.deja_faits(reponse, etat["messages"]):
                reponse = AIMessage("CONCLUSION : le modèle tourne en rond, voir les faits lus.")
        if not reponse.tool_calls and (oublis := verifications_oubliees(etat["messages"], noms)):
            # une consigne s'oublie : le code la rappelle, le modèle choisit l'outil et lit la réponse lui-même
            relance = [*etat["messages"], reponse, HumanMessage("Avant de conclure, il te manque : " + " ; ".join(oublis)
                                                                + ". Appelle les outils qui le donnent, puis conclus.")]
            reponse = await demander(relance)
        return {"messages": [reponse]}

    def suite(etat: MessagesState) -> str:
        return "outils" if etat["messages"][-1].tool_calls else END

    graphe = StateGraph(MessagesState)
    graphe.add_node("modele", appeler_modele)
    graphe.add_node("outils", ToolNode(outils, handle_tool_errors=True))
    graphe.add_edge(START, "modele")
    graphe.add_conditional_edges("modele", suite, ["outils", END])
    graphe.add_edge("outils", "modele")
    return graphe.compile()


def texte_de(contenu) -> str:
    """Le texte d'un message : une chaîne, ou une liste de blocs {"type": "text", "text": …} (format MCP)."""
    if isinstance(contenu, str):
        return contenu
    return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in contenu or [])


FRANCAIS = re.compile(r"\b(le|la|les|des|du|une|est|dans|par|sur|avec|cause que)\b|[éèêàçù]", re.I)
ANGLAIS = re.compile(r"\b(the|we|is|are|was|has|of|to|so|need|should|likely|provide|already|let)\b", re.I)


def conclusion(texte: str) -> str:
    """La réponse finale, sans la réflexion que certains modèles (gpt-oss…) écrivent avant, souvent en anglais."""
    texte = re.sub(r"<(reasoning|think)>.*?</\1>", "", texte, flags=re.S).strip()
    *_, fin = re.split(r"\**CONCLUSION\s*:\**", texte)      # le dernier repère : la réflexion peut aussi le citer
    if fin.strip() and fin != texte:
        return fin.strip(" «»\n")
    # repère oublié : on retire les phrases anglaises du début, jusqu'à la première phrase française
    phrases = re.split(r"(?<=[.!?:])(?=\s|[A-ZÀ-Ü])", texte)
    for i, p in enumerate(phrases):
        if len(FRANCAIS.findall(p)) > len(ANGLAIS.findall(p)):
            return "".join(phrases[i:]).strip()
    return texte


async def _outils_mcp(session) -> list:
    """Les outils que le serveur MCP annonce en lecture seule : l'enquête ne peut rien modifier."""
    from langchain_mcp_adapters.tools import load_mcp_tools
    lecture = {t.name for t in (await session.list_tools()).tools if t.annotations and t.annotations.readOnlyHint}
    return [t for t in await load_mcp_tools(session) if t.name in lecture]


def session_mcp():
    """La connexion au serveur MCP du TP2 (adresse : page Intégrations de la console)."""
    from langchain_mcp_adapters.client import MultiServerMCPClient
    return MultiServerMCPClient({"k8s": {"transport": "streamable_http", "url": config.adresse_mcp()}}).session("k8s")


async def _boucle(alerte: dict, r: dict, noter, rappels: list | None = None) -> None:
    """Fait tourner le graphe et transmet chaque étape à noter(dict)."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from langgraph.errors import GraphRecursionError
    async with session_mcp() as session:
        outils = await _outils_mcp(session)
        if actif("outils"):
            outils = boucle.choisir_outils(alerte, outils)
        noter({"type": "outils", "noms": sorted(t.name for t in outils)})
        graphe, vus, tours = construire_graphe(modele(r), outils), 2, int(r["mcp_tours"])
        depart = {"messages": [SystemMessage(methode(r)), HumanMessage("ALERTE:\n" + json.dumps(alerte, ensure_ascii=False))]}
        try:
            # un tour = un passage dans « modele » et un dans « outils »
            async for etat in graphe.astream(depart, config={"recursion_limit": 2 * tours, "callbacks": rappels or []}, stream_mode="values"):
                for m in etat["messages"][vus:]:
                    if isinstance(m, AIMessage) and m.tool_calls:
                        for a in m.tool_calls:
                            noter({"type": "appel", "id": a["id"], "outil": a["name"], "arguments": a["args"]})
                    elif isinstance(m, AIMessage):
                        noter({"type": "fin", "texte": conclusion(texte_de(m.content))[:TEXTE_MAX]})
                    elif isinstance(m, ToolMessage):
                        texte = texte_de(m.content)
                        noter({"type": "resultat", "id": m.tool_call_id, "outil": m.name, "caracteres": len(texte),
                               "texte": texte[:TEXTE_MAX]})
                vus = len(etat["messages"])
        except boucle.BudgetAtteint as e:
            noter({"type": "limite", "etapes": tours, "raison": str(e)})
        except GraphRecursionError:
            noter({"type": "limite", "etapes": tours})      # assez cherché : le diagnostic se fera avec ce qui est réuni


def mener(alerte: dict, r: dict, suivre=lambda evenements: None, rappels: list | None = None) -> dict:
    """L'enquête complète. suivre(evenements) est appelée à chaque étape (la console l'affiche en direct).
    rappels : observateurs LangChain (Langfuse, voir suivi.py).

    Retour : {"evenements", "observations", "resume", "tours", "duree_s", "erreur"}. Lève une exception si l'enquête
    n'a rien rapporté : main.py revient alors aux faits collectés par le code, comme au TP1."""
    evenements, debut, erreur = [], time.time(), ""

    def noter(e: dict) -> None:
        evenements.append({"t": time.time(), "agent": "react", **e})
        suivre(evenements)

    async def limitee():
        async with asyncio.timeout(config.MCP_DUREE_MAX_S):
            await _boucle(alerte, r, noter, rappels)
    try:
        asyncio.run(limitee())
    except Exception as e:
        erreur = cause(e)
    res = {"evenements": evenements, "observations": observations(evenements), "erreur": erreur,
           "resume": next((e["texte"] for e in evenements if e["type"] == "fin"), ""),
           "tours": compter_tours(evenements), "duree_s": round(time.time() - debut, 1)}
    if not res["observations"]:
        raise RuntimeError(erreur or "le modèle a conclu sans appeler d'outil")
    return res


def cause(e: BaseException) -> str:
    """Les clients MCP emballent leurs erreurs dans des groupes : on descend jusqu'à la vraie cause."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    if isinstance(e, TimeoutError):
        return f"enquête arrêtée après {config.MCP_DUREE_MAX_S} s"
    return f"{type(e).__name__} : {str(e)[:200]}"


def compter_tours(evenements: list[dict]) -> int:
    """Un tour commence quand un appel d'outil ne suit pas un autre appel."""
    types = [e["type"] for e in evenements]
    return sum(t == "appel" and (i == 0 or types[i - 1] != "appel") for i, t in enumerate(types))


def observations(evenements: list[dict]) -> list[dict]:
    """Chaque appel avec son résultat : ce que le diagnostic lira. Les plus anciens sont coupés si l'ensemble est trop long."""
    appels = {e["id"]: e for e in evenements if e["type"] == "appel"}
    obs, reste = [], TOTAL_MAX
    for e in reversed([e for e in evenements if e["type"] == "resultat"]):
        texte = e["texte"][:max(reste, 200)]
        reste -= len(texte)
        try:
            texte = json.loads(texte)      # un vrai objet, sans \\n ni \\" : bien moins de texte à lire pour le modèle
        except ValueError:
            pass                           # du texte simple (logs), ou un résultat coupé
        obs.append({"outil": e["outil"], "arguments": appels.get(e["id"], {}).get("arguments", {}), "resultat": texte})
    return obs[::-1]


def faits_pour_diagnostic(enquete: dict, faits: dict) -> dict:
    """Ce que reçoit le diagnostic du TP1 : les observations de l'enquête à la place des faits choisis par le code.
    Le Deployment et les limites viennent toujours du code : les garde-fous s'en servent."""
    cible = {k: faits[k] for k in ("objet", "nom", "a_savoir") if faits.get(k)} or {"pod": faits.get("pod")}
    return {"namespace": faits.get("namespace"), **cible, "deployment": faits.get("deployment"),
            "limites": faits.get("limites", {}), "enquete": enquete["observations"], "resume_enquete": enquete["resume"]}
