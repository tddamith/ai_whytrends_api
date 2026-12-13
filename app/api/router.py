"""Single place where feature modules are mounted. Add a new module = one line here."""
from fastapi import APIRouter

from app.modules.admin_auth.router import router as admin_auth_router
from app.modules.ai_gateway.router import router as ai_gateway_router
from app.modules.behaviour.router import router as behaviour_router
from app.modules.distribution.overview import router as distribution_overview_router
from app.modules.distribution.articles_router import router as distribution_articles_router
from app.modules.distribution.calendar_router import router as distribution_calendar_router
from app.modules.distribution.creator_router import router as distribution_creator_router
from app.modules.distribution.queue_router import router as distribution_queue_router
from app.modules.distribution.router import router as distribution_router
from app.modules.headlines.router import router as headlines_router
from app.modules.health.router import router as health_router
from app.modules.keywords.router import router as keywords_router
from app.modules.news.router import router as news_router
from app.modules.research.router import router as research_router
from app.modules.seo.editorial import router as editorial_router
from app.modules.seo.public import router as public_router
from app.modules.seo.router import router as seo_router
from app.modules.social.router import router as social_router
from app.modules.social_posts.router import public_router as social_cards_router
from app.modules.social_posts.router import router as social_posts_router
from app.modules.trending.router import router as trending_router
from app.modules.trends.router import router as trends_router
from app.modules.views.router import router as views_router

api_router = APIRouter()
api_router.include_router(health_router)
api_router.include_router(admin_auth_router)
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
api_router.include_router(behaviour_router)
api_router.include_router(headlines_router)
api_router.include_router(distribution_router)
api_router.include_router(distribution_queue_router)
api_router.include_router(distribution_creator_router)
api_router.include_router(distribution_articles_router)
api_router.include_router(distribution_calendar_router)
api_router.include_router(distribution_overview_router)
api_router.include_router(social_posts_router)
api_router.include_router(social_cards_router)
