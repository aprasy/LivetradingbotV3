import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "web_app.main_app:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        log_level="info",
    )
