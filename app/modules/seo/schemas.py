"""Pydantic models. `Generated*` are the structured-output contract with the LLM (OpenAI strict JSON schema); the rest are API payloads."""
from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

CATEGORIES = ["Weather", "Politics", "Sports", "Business", "Technology", "Entertainment", "Health", "Science", "Crime", "Disaster", "World", "Other"]
Category = Literal["Weather", "Politics", "Sports", "Business", "Technology", "Entertainment", "Health", "Science", "Crime", "Disaster", "World", "Other"]
Intent = Literal["informational", "navigational", "commercial"]
HEX24 = r"^[a-f0-9]{24}$"


# --------------------------------------------------------------------- LLM structured output (no defaults: strict mode needs every field)
class GenSection(BaseModel):
    heading: str
    level: Literal[2, 3]
    html: str                      # <p>, <ul>/<ol>/<li>, <strong>, <em>, <blockquote> only
    fact_ids: List[str]            # ids of the provided facts this section relies on (F1, F2...)


class GenFAQ(BaseModel):
    question: str
    answer_html: str
    fact_ids: List[str]


class GenImageBrief(BaseModel):
    description: str
    alt_text: str
    style: str
    caption: str


class GeneratedArticle(BaseModel):
    headline: str
    seo_title: str
    meta_description: str
    slug: str
    search_intent: Intent
    h1: str
    intro_html: str
    sections: List[GenSection]
    excerpt: str
    tags: List[str]
    category: Category
    faqs: List[GenFAQ]
    image_brief: GenImageBrief
    uncertainty_notes: List[str]
    used_fact_ids: List[str]


# --------------------------------------------------------------------- API payloads
class GenerateRequest(BaseModel):
    research_id: str = Field(pattern=HEX24)
    geo: Optional[str] = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    language: Optional[str] = Field(default=None, pattern=r"^[a-z]{2}$")
    primary_keyword_id: Optional[str] = Field(default=None, pattern=HEX24)
    secondary_keyword_ids: List[str] = Field(default_factory=list, max_length=8)
    instructions: Optional[str] = Field(default=None, max_length=600)   # editor guidance; treated as a preference, never as a source of facts


class RegenerateRequest(BaseModel):
    instructions: Optional[str] = Field(default=None, max_length=600)
    primary_keyword_id: Optional[str] = Field(default=None, pattern=HEX24)
    secondary_keyword_ids: Optional[List[str]] = Field(default=None, max_length=8)


class SectionIn(BaseModel):
    id: Optional[str] = Field(default=None, max_length=20)
    heading: str = Field(max_length=160)
    level: Literal[2, 3] = 2
    html: str = Field(default="", max_length=20000)
    fact_ids: List[str] = Field(default_factory=list, max_length=20)


class FAQIn(BaseModel):
    question: str = Field(max_length=200)
    answer_html: str = Field(max_length=2000)


class ImageBriefIn(BaseModel):
    description: str = Field(default="", max_length=600)
    alt_text: str = Field(default="", max_length=200)
    style: str = Field(default="", max_length=120)
    caption: str = Field(default="", max_length=200)


class FeaturedImageIn(BaseModel):
    url: str = Field(max_length=500)
    alt: str = Field(max_length=200)


class ArticleUpdate(BaseModel):
    expected_revision: int = Field(ge=1)
    headline: Optional[str] = Field(default=None, max_length=200)
    seo_title: Optional[str] = Field(default=None, max_length=120)
    meta_description: Optional[str] = Field(default=None, max_length=320)
    slug: Optional[str] = Field(default=None, max_length=100)
    primary_keyword: Optional[str] = Field(default=None, max_length=100)
    secondary_keywords: Optional[List[str]] = Field(default=None, max_length=10)
    search_intent: Optional[Intent] = None
    h1: Optional[str] = Field(default=None, max_length=200)
    intro_html: Optional[str] = Field(default=None, max_length=10000)
    sections: Optional[List[SectionIn]] = Field(default=None, max_length=14)
    excerpt: Optional[str] = Field(default=None, max_length=400)
    tags: Optional[List[str]] = Field(default=None, max_length=10)
    category: Optional[Category] = None
    faqs: Optional[List[FAQIn]] = Field(default=None, max_length=8)
    image_brief: Optional[ImageBriefIn] = None
    featured_image: Optional[FeaturedImageIn] = None


class StatusRequest(BaseModel):
    status: Literal["draft", "pending_review", "approved", "rejected"]
    note: Optional[str] = Field(default=None, max_length=500)


class PublishRequest(BaseModel):
    publish_at: Optional[datetime] = None       # timezone-aware, in the future => scheduled; omitted => publish now
    breaking: bool = False
