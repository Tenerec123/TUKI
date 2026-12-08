"""Weather lookups via wttr.in, shared by the LLM tool and the voice fast path."""

import json
import os
import time
import urllib.parse
import urllib.request

# In-process cache (deploy perf work, Dec 2026): avoids repeated cold
# external calls on the hot voice fast path.
_WEATHER_CACHE: dict[str, tuple[float, dict]] = {}
_WEATHER_CACHE_TTL = 600.0  # seconds


def get_weather(city: str | None = None) -> dict:
    """Current weather and a 3-day forecast for ``city``.

    ``city=None`` falls back to WEATHER_DEFAULT_CITY from the environment.
    Errors come back as ``{"error": ...}`` dicts instead of raising: both
    callers (the LLM tool and the voice fast path) degrade gracefully.
    """
    if city is None:
        city = os.environ.get('WEATHER_DEFAULT_CITY', '')
        if not city:
            return {'error': 'No city specified and WEATHER_DEFAULT_CITY not set in .env'}

    cache_key = city
    now = time.time()
    cached = _WEATHER_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < _WEATHER_CACHE_TTL:
        return cached[1]

    try:
        encoded = urllib.parse.quote(city)
        url = f"https://wttr.in/{encoded}?format=j1"
        with urllib.request.urlopen(url, timeout=10) as response:
            data = json.loads(response.read().decode())

        current = data['current_condition'][0]
        result = {
            'city': data['nearest_area'][0]['areaName'][0]['value'],
            'country': data['nearest_area'][0]['country'][0]['value'],
            'temp_c': current['temp_C'],
            'feels_like_c': current['FeelsLikeC'],
            'humidity': current['humidity'],
            'wind_kph': current['windspeedKmph'],
            'wind_dir': current['winddir16Point'],
            'visibility_km': current['visibility'],
            'uv_index': current['uvIndex'],
            'condition': current['weatherDesc'][0]['value'],
            'forecast': []
        }

        for day in data['weather'][:3]:
            result['forecast'].append({
                'date': day['date'],
                'max_temp': day['maxtempC'],
                'min_temp': day['mintempC'],
                'condition': day['hourly'][0]['weatherDesc'][0]['value'],
                'chance_of_rain': day['hourly'][0]['chanceofrain']
            })

        if not (isinstance(result, dict) and "error" in result):
            _WEATHER_CACHE[cache_key] = (time.time(), result)
        return result
    except Exception as e:
        return {'error': f'Failed to get weather: {str(e)}'}
