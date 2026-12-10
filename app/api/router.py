"""Single place where feature modules are mounted. Add a new module = one line here."""
from fastapi import APIRouter

from app.modules.ai_gateway.router import router as ai_gateway_router
from app.modules.health.router import router as health_router
from app.modules.keywords.router import router as keywords_router
from app.modules.news.router import router as news_router
from app.modules.research.router import router as research_router
from app.modules.seo.editorial import router as editorial_router
from app.modules.seo.public import router as public_router
from app.modules.seo.router import router as seo_router
from app.modules.social.router import router as social_router
from app.modules.trending.router import router as trending_router
from app.modules.trends.router import router as trends_router
from app.modules.views.router import router as views_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(ai_gateway_router)
api_router.include_router(trending_router)
api_router.include_router(trends_router)
api_router.include_router(news_router)
api_router.include_router(research_router)
api_router.include_router(keywords_router)
api_router.include_router(seo_router)
api_router.include_router(public_router)
api_router.include_router(editorial_router)
api_router.include_router(social_router)
api_router.include_router(views_router)
