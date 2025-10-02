from dotenv import load_dotenv
import os
import spotipy
from spotipy.oauth2 import SpotifyOAuth

load_dotenv()
sp = spotipy.Spotify(
    auth_manager=SpotifyOAuth(
        scope="user-read-email",
        client_id=os.getenv("SPOTIPY_CLIENT_ID"),
        client_secret=os.getenv("SPOTIPY_CLIENT_SECRET"),
        redirect_uri=os.getenv(
            "SPOTIPY_REDIRECT_URI", "http://127.0.0.1:9090/callback"
        ),
        open_browser=True,
        cache_path=".spotify_cache",
    )
)
me = sp.me()
print(f"✅ Auth OK. Logged in as: {me['display_name']} ({me['id']})")
