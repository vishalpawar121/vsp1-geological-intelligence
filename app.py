import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import pydeck as pdk
import requests
import streamlit as st

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None
    types = None


st.set_page_config(
    page_title="VSP-1 Geological Intelligence",
    page_icon="🧬",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    .stApp { background: linear-gradient(135deg, #0B1120 0%, #111827 100%); color: #E5E7EB; }
    [data-testid="stHeader"] { background: rgba(11, 17, 32, 0.92); }
    [data-testid="stSidebar"] { background: #0B1120; border-right: 1px solid #263449; }
    [data-testid="stMetric"] { background: #111C2E; border: 1px solid #2B3A50; padding: 1rem; border-radius: 0.75rem; }
    [data-testid="stMetricLabel"] { color: #94A3B8; }
    .hero { background: linear-gradient(120deg, #111C2E, #17243A); border: 1px solid #2B3A50;
            border-radius: 1rem; padding: 1.5rem 2rem; margin-bottom: 1.25rem; }
    .hero h1 { margin: 0; color: #F8FAFC; }
    .hero p { color: #94A3B8; margin: .35rem 0 0; }
    div[data-testid="stTabs"] button { color: #CBD5E1; }
    </style>
    """,
    unsafe_allow_html=True,
)


@st.cache_data(ttl=86400, show_spinner=False)
def geocode_location(loc_string):
    """Resolve a location with Open-Meteo, retaining a safe fallback on outages."""
    fallback = {
        "latitude": 18.5204,
        "longitude": 73.8567,
        "elevation": 560.0,
        "city": "Pune (fallback)",
        "error": None,
    }
    query = (loc_string or "").strip()
    if not query:
        fallback["error"] = "Enter a location to geocode; showing the Pune fallback."
        return fallback
    try:
        response = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": query, "count": 1, "language": "en", "format": "json"},
            timeout=8,
        )
        response.raise_for_status()
        results = response.json().get("results") or []
        if not results:
            fallback["error"] = f"No match found for '{query}'; showing the Pune fallback."
            return fallback
        result = results[0]
        city = result.get("name", query)
        qualifiers = [result.get("admin1"), result.get("country")]
        city += ", " + ", ".join(dict.fromkeys(item for item in qualifiers if item and item != city)) if any(qualifiers) else ""
        return {
            "latitude": float(result["latitude"]),
            "longitude": float(result["longitude"]),
            "elevation": float(result.get("elevation") or 0.0),
            "city": city,
            "error": None,
        }
    except (requests.RequestException, ValueError, KeyError) as exc:
        fallback["error"] = f"Geocoding unavailable ({exc}); showing the Pune fallback."
        return fallback


@st.cache_data(ttl=900, show_spinner=False)
def get_earthquakes(latitude, longitude):
    """Fetch the last 30 days of USGS events within 1,500 km of the site."""
    try:
        start_time = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
        response = requests.get(
            "https://earthquake.usgs.gov/fdsnws/event/1/query",
            params={
                "format": "geojson",
                "latitude": latitude,
                "longitude": longitude,
                "maxradiuskm": 1500,
                "starttime": start_time,
                "orderby": "time",
                "limit": 2000,
            },
            timeout=15,
        )
        response.raise_for_status()
        features = response.json().get("features", [])
        events = []
        for feature in features:
            properties = feature.get("properties") or {}
            coordinates = (feature.get("geometry") or {}).get("coordinates") or []
            if len(coordinates) < 3 or properties.get("mag") is None:
                continue
            magnitude = float(properties["mag"])
            events.append({
                "place": properties.get("place") or "Unknown location",
                "magnitude": magnitude,
                "depth_km": float(coordinates[2]),
                "longitude": float(coordinates[0]),
                "latitude": float(coordinates[1]),
                "time": datetime.fromtimestamp(properties["time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if properties.get("time") else "Unknown",
                "elevation_m": max(magnitude, 0.1) * 12000,
                "color_r": 255,
                "color_g": max(40, 210 - int(max(magnitude, 0) * 25)),
                "color_b": 70,
            })
        events.sort(key=lambda event: event["magnitude"], reverse=True)
        return events, None
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        return [], f"USGS feed unavailable: {exc}"


@st.cache_data(ttl=900, show_spinner=False)
def get_weather(latitude, longitude):
    try:
        response = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": latitude, "longitude": longitude, "current": "temperature_2m,relative_humidity_2m,precipitation,wind_speed_10m,wind_direction_10m"},
            timeout=10,
        )
        response.raise_for_status()
        return response.json().get("current") or {}, None
    except (requests.RequestException, ValueError, TypeError) as exc:
        return {}, f"Weather service unavailable: {exc}"


@st.cache_resource(show_spinner=False)
def get_agi_client(api_key):
    if not api_key or genai is None:
        return None
    try:
        return genai.Client(api_key=api_key)
    except Exception:
        return None


def get_gemini_key():
    try:
        return st.secrets.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY")
    except Exception:
        return os.getenv("GEMINI_API_KEY")


def suitability_assessment(soil, moisture, ph, seismic_risk):
    soil_scores = {"Hard Rock": 40, "Alluvial": 34, "Sandy": 27, "Soft Clay": 18, "Black Cotton": 12}
    soil_notes = {
        "Hard Rock": "Use rock-socketed or shallow spread foundations after confirming rock continuity.",
        "Alluvial": "Verify settlement and liquefaction potential; consider raft or deep foundations where needed.",
        "Sandy": "Check density and groundwater; densification or deep foundations may be required.",
        "Soft Clay": "Assess consolidation and bearing capacity; consider ground improvement or piles.",
        "Black Cotton": "Control expansive-soil movement with under-reamed piles or a suitably designed raft; isolate moisture sources.",
    }
    moisture_score = max(0, 20 - abs(moisture - 30) * (20 / 70))
    ph_score = max(0, 20 - abs(ph - 6.75) * (20 / 6.75))
    seismic_score = max(0, 20 - (seismic_risk - 1) * (20 / 9))
    score = round(min(100, max(0, soil_scores[soil] + moisture_score + ph_score + seismic_score)))
    recommendations = [soil_notes[soil]]
    if moisture > 60:
        recommendations.append("High moisture: investigate drainage and groundwater; reassess bearing capacity before design.")
    elif moisture < 10:
        recommendations.append("Low moisture: evaluate seasonal moisture changes and shrink-swell behavior.")
    if not 6.0 <= ph <= 7.5:
        recommendations.append("Out-of-range pH: test soil and groundwater chemistry and specify compatible concrete protection.")
    if seismic_risk >= 7:
        recommendations.append("Elevated seismic risk: require a site-specific seismic and liquefaction assessment and ductile detailing.")
    if score < 70:
        recommendations.append("Complete a geotechnical investigation and remediation design before selecting foundations.")
    return score, recommendations


# Site configuration
st.sidebar.markdown("### ⚙️ Site Configuration")
location = st.sidebar.text_input("📍 Target location", value="Pune, Maharashtra")
site = geocode_location(location)
lat, lon = site["latitude"], site["longitude"]
soil_types = ["Hard Rock", "Alluvial", "Sandy", "Soft Clay", "Black Cotton"]
selected_soil = st.sidebar.selectbox("🌍 Soil type", soil_types, index=4)
project_types = ["Residential", "Smart City", "Bridge", "Hospital", "Industrial"]
selected_project = st.sidebar.selectbox("🏗️ Project type", project_types)
seismic = st.sidebar.slider("📊 Seismic risk index", 1, 10, 5)

with st.spinner("Loading nearby seismic activity..."):
    earthquakes, earthquake_error = get_earthquakes(lat, lon)

st.markdown(
    "<div class='hero'><h1>🧬 VSP-1 Geological Intelligence</h1>"
    "<p>Enterprise site intelligence · Geotechnical suitability · Live seismic and environmental data</p></div>",
    unsafe_allow_html=True,
)

kpi1, kpi2, kpi3, kpi4 = st.columns(4)
kpi1.metric("Target Site", site["city"])
kpi2.metric("Coordinates", f"{lat:.4f}, {lon:.4f}")
kpi3.metric("Elevation", f"{site['elevation']:,.0f} m")
kpi4.metric("Nearby Quakes (1500 km)", "Unavailable" if earthquake_error else f"{len(earthquakes):,}")
if site["error"]:
    st.warning(site["error"])

agi_tab, map_tab, soil_tab, ops_tab = st.tabs([
    "🧠 AGI Advisor",
    "🌍 3D Seismic & Geo Map",
    "🔬 Geotechnical Scanner",
    "📡 Environment & Ops",
])

with agi_tab:
    st.subheader("Geological Intelligence Advisor")
    if "messages" not in st.session_state:
        st.session_state.messages = []
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
    if prompt := st.chat_input("Ask about site risk, foundations, or project planning..."):
        st.session_state.messages.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        api_key = get_gemini_key()
        client = get_agi_client(api_key)
        if client is None:
            reply = "AGI Advisor is unavailable. Configure GEMINI_API_KEY in Streamlit secrets (or the environment) and install google-genai."
        else:
            context = {
                "resolved_location": site["city"],
                "latitude": lat,
                "longitude": lon,
                "elevation_m": site["elevation"],
                "soil_type": selected_soil,
                "project_type": selected_project,
                "seismic_risk_index": seismic,
                "nearby_earthquake_count_1500km_30d": None if earthquake_error else len(earthquakes),
                "earthquake_feed_status": earthquake_error or "live",
            }
            history = st.session_state.messages[-7:-1]
            system_instruction = (
                "You are VSP-1, a careful geological and geotechnical decision-support assistant. "
                "Ground advice in the provided site context, distinguish estimates from verified field data, "
                "and recommend qualified engineering review for safety-critical decisions."
            )
            try:
                response = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=f"Site context: {context}\nRecent chat history: {history}\nUser question: {prompt}",
                    config=types.GenerateContentConfig(system_instruction=system_instruction, temperature=0.3) if types else None,
                )
                reply = response.text or "The advisor returned no response. Please try again."
            except Exception as exc:
                reply = f"AGI request failed: {exc}"
        st.session_state.messages.append({"role": "assistant", "content": reply})
        with st.chat_message("assistant"):
            st.markdown(reply)

with map_tab:
    st.subheader("Live USGS Earthquake Activity · 30-day window")
    if earthquake_error:
        st.warning(earthquake_error)
    layers = [
        pdk.Layer(
            "ScatterplotLayer",
            data=[{"longitude": lon, "latitude": lat, "name": site["city"]}],
            get_position="[longitude, latitude]",
            get_radius=350,
            get_fill_color=[34, 211, 238, 230],
            get_line_color=[255, 255, 255, 220],
            line_width_min_pixels=2,
            stroked=True,
            pickable=True,
        )
    ]
    if earthquakes:
        layers.append(
            pdk.Layer(
                "ColumnLayer",
                data=earthquakes,
                get_position="[longitude, latitude]",
                get_elevation="elevation_m",
                get_fill_color="[color_r, color_g, color_b, 190]",
                get_radius=1800,
                elevation_scale=1,
                extruded=True,
                pickable=True,
                auto_highlight=True,
            )
        )
    deck = pdk.Deck(
        layers=layers,
        initial_view_state=pdk.ViewState(latitude=lat, longitude=lon, zoom=4, pitch=50, bearing=0),
        map_style="https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json",
        tooltip={"html": "<b>{place}</b><br/>Magnitude: {magnitude}<br/>Depth: {depth_km} km", "style": {"backgroundColor": "#111827", "color": "white"}},
    )
    st.pydeck_chart(deck, use_container_width=True)
    st.caption("Cyan marker: target site · Raised columns: nearby USGS events; height scales with magnitude.")
    if earthquakes:
        st.markdown("#### Top 10 nearby earthquakes by magnitude")
        quake_table = pd.DataFrame(earthquakes[:10])[ ["time", "place", "magnitude", "depth_km"] ]
        quake_table.columns = ["Time (UTC)", "Place", "Magnitude", "Depth (km)"]
        st.dataframe(quake_table, use_container_width=True, hide_index=True)
    elif not earthquake_error:
        st.info("No qualifying USGS earthquakes were reported within 1,500 km during the last 30 days.")

with soil_tab:
    st.subheader("Geotechnical Suitability Assessment")
    left, right = st.columns([1, 2])
    with left:
        moisture = st.slider("Soil moisture (%)", 0, 100, 25)
        ph = st.number_input("Soil pH", min_value=0.0, max_value=14.0, value=7.0, step=0.1)
    score, recommendations = suitability_assessment(selected_soil, moisture, ph, seismic)
    with right:
        st.metric("Weighted suitability score", f"{score}/100", help="Soil type 40 points, moisture 20, pH 20, seismic risk 20.")
        st.progress(score / 100)
        st.markdown("**Foundation and remediation guidance**")
        for recommendation in recommendations:
            st.write(f"- {recommendation}")
        st.caption("Screening estimate only; not a substitute for site investigation or engineering design.")

with ops_tab:
    st.subheader("Environment & Operations")
    st.markdown(f"**Current conditions near {site['city']}**")
    weather, weather_error = get_weather(lat, lon)
    if weather_error:
        st.warning(weather_error)
    elif weather:
        weather_cols = st.columns(5)
        weather_cols[0].metric("Temperature", f"{weather.get('temperature_2m', '--')} °C")
        weather_cols[1].metric("Relative humidity", f"{weather.get('relative_humidity_2m', '--')} %")
        weather_cols[2].metric("Precipitation", f"{weather.get('precipitation', '--')} mm")
        weather_cols[3].metric("Wind speed", f"{weather.get('wind_speed_10m', '--')} km/h")
        weather_cols[4].metric("Wind direction", f"{weather.get('wind_direction_10m', '--')}°")
    else:
        st.info("No current weather observations are available.")
    st.caption(f"Weather data source: Open-Meteo · Updated: {weather.get('time', 'unavailable')}")
    st.markdown("---")
    st.write("Clear cached geocoding, seismic, weather, and advisor-client data.")
    if st.button("Clear application cache", type="secondary"):
        st.cache_data.clear()
        st.cache_resource.clear()
        st.success("Application cache cleared.")
        st.rerun()

st.markdown("---")
st.caption(f"Last loaded: {datetime.now(timezone.utc).isoformat(timespec='seconds')} · VSP-1 Geological Intelligence")