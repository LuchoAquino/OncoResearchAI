"""Modelo relacional. Una tabla por entidad; las tablas de cruce enlazan fuentes entre sí.

Convenciones:
- `source_run` guarda la carpeta de datos crudos de la que salió cada fila (trazabilidad).
- Los campos que pueden faltar en la fuente son `| None`: lo desconocido es NULL, no "".
- Seguimiento de cambios (carga incremental): `content_hash` resume el registro tal como llegó
  de la fuente; `first_seen_at` / `updated_at` dicen cuándo apareció y cuándo cambió por última
  vez (NULL en las filas cargadas antes de existir el seguimiento).
"""

from datetime import date, datetime

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Tracked:
    """Columnas de seguimiento comunes a ensayos, artículos y fichas."""

    content_hash: Mapped[str | None] = mapped_column(String(64))
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- ensayos clínicos
class Trial(Tracked, Base):
    __tablename__ = "trials"

    nct_id: Mapped[str] = mapped_column(String(11), primary_key=True)
    brief_title: Mapped[str] = mapped_column(Text)
    official_title: Mapped[str | None] = mapped_column(Text)
    brief_summary: Mapped[str | None] = mapped_column(Text)
    study_type: Mapped[str | None] = mapped_column(String(32))
    overall_status: Mapped[str | None] = mapped_column(String(32))
    # Lista: ['PHASE1','PHASE2'] = ensayo fase 1/2. Vacía = estudio sin fases (observacional).
    phases: Mapped[list[str]] = mapped_column(ARRAY(String(16)), default=list)
    conditions: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    sponsor_name: Mapped[str | None] = mapped_column(Text)
    sponsor_class: Mapped[str | None] = mapped_column(
        String(16)
    )  # INDUSTRY, NIH, OTHER...
    # La API da fechas parciales ("2024-05"); se guardan como el primer día del mes.
    start_date: Mapped[date | None] = mapped_column(Date)
    completion_date: Mapped[date | None] = mapped_column(Date)
    enrollment: Mapped[int | None] = mapped_column(Integer)
    has_results: Mapped[bool] = mapped_column(Boolean, default=False)
    # Fecha en que ClinicalTrials.gov publicó el último cambio de la ficha.
    last_update_posted: Mapped[date | None] = mapped_column(Date)
    # PMIDs que el ensayo cita entre sus referencias: sirven para enlazarlo con artículos que
    # lleguen más tarde (ver load.link_trials_publications).
    reference_pmids: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), default=list, server_default="{}"
    )
    source_run: Mapped[str] = mapped_column(String(64))

    interventions: Mapped[list["TrialIntervention"]] = relationship(
        back_populates="trial", cascade="all, delete-orphan"
    )


class TrialIntervention(Base):
    __tablename__ = "trial_interventions"

    id: Mapped[int] = mapped_column(primary_key=True)
    nct_id: Mapped[str] = mapped_column(
        ForeignKey("trials.nct_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(Text)
    type: Mapped[str | None] = mapped_column(
        String(32)
    )  # DRUG, BIOLOGICAL, PROCEDURE...
    other_names: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)

    trial: Mapped[Trial] = relationship(back_populates="interventions")


# ---------------------------------------------------------------- literatura
class Publication(Tracked, Base):
    __tablename__ = "publications"

    # "MED:42678759", "PPR:PPR123"...  PMID y DOI pueden faltar (preprints), así que
    # ninguno sirve de clave primaria.
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    source: Mapped[str] = mapped_column(String(8))
    pmid: Mapped[str | None] = mapped_column(String(16), index=True)
    doi: Mapped[str | None] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(Text)
    abstract: Mapped[str | None] = mapped_column(Text)
    journal: Mapped[str | None] = mapped_column(Text)
    pub_year: Mapped[int | None] = mapped_column(Integer, index=True)
    pub_types: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    is_open_access: Mapped[bool] = mapped_column(Boolean, default=False)
    cited_by_count: Mapped[int | None] = mapped_column(Integer)
    # Cuándo lo indexó Europe PMC por primera vez (≈ cuándo apareció).
    first_index_date: Mapped[date | None] = mapped_column(Date)
    # Título normalizado + año: detecta el mismo artículo con otro id (preprint y publicado).
    title_key: Mapped[str | None] = mapped_column(Text, index=True)
    source_run: Mapped[str] = mapped_column(String(64))


# ---------------------------------------------------------------- fichas técnicas (FDA)
class Label(Tracked, Base):
    __tablename__ = "labels"

    set_id: Mapped[str] = mapped_column(
        String(64), primary_key=True
    )  # identidad de la ficha
    version: Mapped[int | None] = mapped_column(Integer)
    effective_date: Mapped[date | None] = mapped_column(Date)
    # Solo existen si la ficha trae el bloque `openfda` (en ~44 % de los casos NO lo trae).
    generic_name: Mapped[str | None] = mapped_column(Text)
    brand_name: Mapped[str | None] = mapped_column(Text)
    manufacturer: Mapped[str | None] = mapped_column(Text)
    source_run: Mapped[str] = mapped_column(String(64))

    sections: Mapped[list["LabelSection"]] = relationship(
        back_populates="label", cascade="all, delete-orphan"
    )


class LabelSection(Base):
    """Una fila por sección (indications_and_usage, clinical_studies...): ya listas para trocear."""

    __tablename__ = "label_sections"

    id: Mapped[int] = mapped_column(primary_key=True)
    set_id: Mapped[str] = mapped_column(
        ForeignKey("labels.set_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text)

    label: Mapped[Label] = relationship(back_populates="sections")


# ---------------------------------------------------------------- fármacos (alineación)
class Drug(Base):
    __tablename__ = "drugs"

    id: Mapped[int] = mapped_column(primary_key=True)
    canonical_name: Mapped[str] = mapped_column(
        String(128), unique=True
    )  # nombre INN en minúscula
    chembl_id: Mapped[str | None] = mapped_column(
        String(32), unique=True
    )  # llega con ChEMBL
    mechanism: Mapped[str | None] = mapped_column(Text)

    synonyms: Mapped[list["DrugSynonym"]] = relationship(
        back_populates="drug", cascade="all, delete-orphan"
    )


class DrugSynonym(Base):
    __tablename__ = "drug_synonyms"

    id: Mapped[int] = mapped_column(primary_key=True)
    drug_id: Mapped[int] = mapped_column(
        ForeignKey("drugs.id", ondelete="CASCADE"), index=True
    )
    synonym: Mapped[str] = mapped_column(String(256), index=True)  # en minúscula
    kind: Mapped[str] = mapped_column(String(16))  # inn | brand | code | other
    source: Mapped[str] = mapped_column(String(16))  # manual | chembl | openfda

    drug: Mapped[Drug] = relationship(back_populates="synonyms")


# ---------------------------------------------------------------- tablas de cruce
class TrialPublication(Base):
    __tablename__ = "trial_publications"

    nct_id: Mapped[str] = mapped_column(
        ForeignKey("trials.nct_id", ondelete="CASCADE"), primary_key=True
    )
    publication_id: Mapped[str] = mapped_column(
        ForeignKey("publications.id", ondelete="CASCADE"), primary_key=True
    )
    # CÓMO se enlazó: "abstract_mention" (el artículo cita el NCT) o "trial_reference"
    # (el ensayo lista el artículo entre sus referencias). Permite medir la fiabilidad.
    link_type: Mapped[str] = mapped_column(String(24), primary_key=True)


class TrialDrug(Base):
    __tablename__ = "trial_drugs"

    nct_id: Mapped[str] = mapped_column(
        ForeignKey("trials.nct_id", ondelete="CASCADE"), primary_key=True
    )
    drug_id: Mapped[int] = mapped_column(
        ForeignKey("drugs.id", ondelete="CASCADE"), primary_key=True
    )
    matched_text: Mapped[str] = mapped_column(
        Text
    )  # qué texto del ensayo provocó el vínculo


class PublicationDrug(Base):
    __tablename__ = "publication_drugs"

    publication_id: Mapped[str] = mapped_column(
        ForeignKey("publications.id", ondelete="CASCADE"), primary_key=True
    )
    drug_id: Mapped[int] = mapped_column(
        ForeignKey("drugs.id", ondelete="CASCADE"), primary_key=True
    )
    matched_text: Mapped[str] = mapped_column(Text)
    # Si el fármaco está en el título, el artículo trata de él; si solo está en el
    # abstract, puede ser una mención de pasada (comparación, contexto).
    in_title: Mapped[bool] = mapped_column(Boolean)


class LabelDrug(Base):
    __tablename__ = "label_drugs"

    set_id: Mapped[str] = mapped_column(
        ForeignKey("labels.set_id", ondelete="CASCADE"), primary_key=True
    )
    drug_id: Mapped[int] = mapped_column(
        ForeignKey("drugs.id", ondelete="CASCADE"), primary_key=True
    )
    matched_text: Mapped[str] = mapped_column(Text)
    # "openfda_name" (nombre del bloque openfda) o "text" (buscado en el texto de la ficha)
    match_source: Mapped[str] = mapped_column(String(16))


class PublicationExtraction(Base):
    """Datos sacados de un abstract por un LLM. Es un dato DERIVADO y de pago (cuota de API):
    por eso no lleva FK a publications y `load` no la vacía al recargar los datos crudos."""

    __tablename__ = "publication_extractions"

    publication_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    model: Mapped[str] = mapped_column(String(64))
    study_kind: Mapped[str | None] = mapped_column(String(24))
    treatment_line: Mapped[str | None] = mapped_column(String(24))
    n_patients: Mapped[int | None] = mapped_column(Integer)
    orr_percent: Mapped[float | None] = mapped_column(Float)
    pfs_months: Mapped[float | None] = mapped_column(Float)
    os_months: Mapped[float | None] = mapped_column(Float)
    # Campos numéricos cuya cifra NO aparece literalmente en el abstract (posible invento).
    unverified_fields: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), default=list
    )
    raw_output: Mapped[dict] = mapped_column(JSON)


# ---------------------------------------------------------------- carga incremental
class AppliedRun(Base):
    """Qué descargas crudas (data/raw/<fuente>/<carpeta>) ya se cargaron en la base."""

    __tablename__ = "applied_runs"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8))  # full | delta
    n_records: Mapped[int] = mapped_column(Integer)
    source_meta: Mapped[dict] = mapped_column(JSON, default=dict)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Change(Base):
    """Un cambio que merece contarse (pestaña "What's new"). Solo cambios con significado:
    un recuento de citas que sube no se registra; un ensayo que pasa a reclutar, sí.

    change_type: new | status_change | phase_change | results_posted | preprint_published |
                 label_updated | removed
    Se conserva aunque el documento se borre después (es el historial).
    """

    __tablename__ = "changes"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    source_run: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(16))  # trial | publication | label
    entity_id: Mapped[str] = mapped_column(String(64), index=True)
    change_type: Mapped[str] = mapped_column(String(24), index=True)
    title: Mapped[str | None] = mapped_column(Text)  # para mostrarlo sin otra consulta
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    # Cuándo ocurrió en la fuente (última actualización del ensayo, indexado del artículo...).
    source_date: Mapped[date | None] = mapped_column(Date)


class IndexedDoc(Base):
    """Qué versión de cada documento está indexada en cada colección de Qdrant.

    `doc_hash` resume todo lo que va a Qdrant (texto + metadatos como fármacos o estado): si el
    documento cambia en Postgres, su hash ya no coincide y el indexado incremental lo rehace.
    Los PDFs de congresos no están aquí: tienen su propio script (ingestion/manual_pdfs.py).
    """

    __tablename__ = "indexed_docs"

    collection: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(16))  # trial | publication | label
    doc_hash: Mapped[str] = mapped_column(String(64))
    n_chunks: Mapped[int] = mapped_column(Integer)
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class PipelineRun(Base):
    """Una ejecución de la actualización diaria (onco_research_ai.pipeline).

    status: running | ok | warning (terminó, pero alguna descarga fue parcial) | failed.
    La UI toma de aquí la fecha de "datos actualizados el ...": el último ok/warning.
    """

    __tablename__ = "pipeline_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(8), default="running")
    trigger: Mapped[str] = mapped_column(
        String(16), default="manual"
    )  # schedule | manual
    step: Mapped[str | None] = mapped_column(String(16))  # último paso empezado
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text)


class AskUsage(Base):
    """Preguntas al agente por persona y día (despliegue público). `client` es un hash de la IP
    con un secreto: la IP nunca se guarda."""

    __tablename__ = "ask_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    client: Mapped[str] = mapped_column(String(32), primary_key=True)
    n: Mapped[int] = mapped_column(Integer, default=0)


class AnswerCache(Base):
    """Respuestas ya dadas. La clave incluye la versión de los datos (fecha de la última
    actualización): tras cada actualización diaria, las respuestas viejas dejan de usarse."""

    __tablename__ = "answer_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    question: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(16))
    data_version: Mapped[str] = mapped_column(String(40))
    result: Mapped[dict] = mapped_column(JSON)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
