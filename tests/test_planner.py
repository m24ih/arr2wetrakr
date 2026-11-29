from copy import deepcopy
from types import SimpleNamespace

from arr2wetrakr.planner import plan_sync


def inventory(**kwargs):
    return SimpleNamespace(
        **{
            key: kwargs.get(key, [])
            for key in ("movies", "series", "episodes", "movie_files", "episode_files")
        }
    )


def test_missing_movies_and_existing_tracking_are_independent_and_inputs_unchanged():
    data = inventory(
        movies=[
            {"id": 1, "tmdbId": 1, "movieFileId": 10},
            {"id": 2, "tmdbId": 2, "monitored": True},
            {"id": 3, "tmdbId": 3, "monitored": True},
        ],
        movie_files=[{"id": 10, "mediaInfo": {"videoResolution": "1080p"}}],
    )
    tracking = [{"movie": {"ids": {"tmdb": 2}}, "status": "watched"}]
    original = deepcopy((data, tracking))
    plan = plan_sync(data, [], [], tracking, [], digital_source="jellyfin")
    assert plan.tracking["movies"] == [{"ids": {"tmdb": 3}, "status": "planning"}]
    assert plan.library["movies"][0]["metadata"] == {
        "media_type": "digital",
        "resolution": "hd_1080p",
    }
    assert plan.library["movies"][0]["collected_at"] == "unknown"
    assert plan.library["movies"][0]["digital_source"] == "jellyfin"
    assert (data, tracking) == original


def test_group_episodes_and_repeat_without_replacing_existing():
    data = inventory(
        series=[{"id": 1, "tvdbId": 99, "monitored": True}],
        episodes=[
            {"seriesId": 1, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 10},
            {"seriesId": 1, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 11},
            {"seriesId": 1, "seasonNumber": 1, "episodeNumber": 3, "monitored": True},
            {"seriesId": 1, "seasonNumber": 0, "episodeNumber": 1, "episodeFileId": 10},
        ],
        episode_files=[
            {"id": 10, "mediaInfo": {"videoResolution": "1080p"}},
            {"id": 11, "mediaInfo": {"videoResolution": "720p"}},
        ],
    )
    plan = plan_sync(data, [], [], [], [])
    assert plan.counts["library_show_copies"] == 2
    assert plan.counts["library_episodes"] == 3
    assert plan.tracking["shows"] == [{"ids": {"tvdb": 99}, "status": "planning"}]
    rows = [
        {
            "show": {"ids": {"tvdb": 99}},
            "season_number": 1,
            "number": n,
            "library": {"copy_key": "manual"},
        }
        for n in (1, 2)
    ]
    rows.append({"show": {"ids": {"tvdb": 99}}, "season_number": 0, "number": 1})
    again = plan_sync(data, [], rows, [], [{"ids": {"tvdb": 99}}])
    assert again.library["shows"] == []
    assert again.tracking["shows"] == []
    assert plan.library == plan_sync(data, [], [], [], []).library


def test_ambiguous_identity_and_unmonitored_series_do_not_plan():
    data = inventory(
        movies=[{"tmdbId": 1, "imdbId": "tt1", "monitored": True}],
        series=[{"id": 1, "tvdbId": 8, "monitored": False}],
        episodes=[
            {"seriesId": 1, "seasonNumber": 1, "episodeNumber": 1, "monitored": True}
        ],
    )
    plan = plan_sync(data, [], [], [{"ids": {"tmdb": 1, "imdb": "tt2"}}], [])
    assert plan.tracking == {"movies": [], "shows": []}
    assert any("Ambiguous" in note for note in plan.notes)


def test_manual_movie_copy_is_not_overwritten():
    data = inventory(
        movies=[{"id": 1, "tmdbId": 1, "movieFileId": 10}], movie_files=[{"id": 10}]
    )
    plan = plan_sync(
        data,
        [{"ids": {"tmdb": 1}, "library": {"copies": [{"ownership": "owned"}]}}],
        [],
        [],
        [],
    )
    assert plan.library["movies"] == []


def test_actual_arr_media_info_formats_and_unknowns():
    from arr2wetrakr.planner import _metadata

    assert _metadata(
        {
            "mediaInfo": {
                "resolution": "1920x1080",
                "scanType": "Interlaced",
                "videoDynamicRangeType": "DV HDR10",
                "audioCodec": "TrueHD Atmos",
                "audioChannels": 7.1,
            }
        }
    ) == {
        "media_type": "digital",
        "resolution": "hd_1080i",
        "hdr": "dolby_vision",
        "audio": "dolby_atmos",
        "audio_channels": "7.1",
    }
    for codec, expected in (
        ("EAC3 Atmos", "dolby_digital_plus_atmos"),
        ("DTS-X", "dts_x"),
        ("DTS-HD HRA", "dts_hr"),
    ):
        assert _metadata({"mediaInfo": {"audioCodec": codec}})["audio"] == expected
    assert _metadata(
        {
            "mediaInfo": {
                "resolution": "1920x1080",
                "videoDynamicRange": "HDR",
                "audioCodec": "unknown",
            }
        }
    ) == {"media_type": "digital"}
    assert (
        _metadata(
            {
                "mediaInfo": {
                    "resolution": "720x576",
                    "scanType": "Progressive",
                    "videoDynamicRangeType": "HDR10Plus",
                }
            }
        )["resolution"]
        == "sd_576p"
    )


def test_episode_tvdb_conflicts_and_wrapped_rows_are_safe():
    data = inventory(
        series=[{"id": 1, "tvdbId": 99}],
        episodes=[
            {
                "seriesId": 1,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "tvdbId": 100,
                "episodeFileId": 10,
            }
        ],
        episode_files=[{"id": 10}],
    )
    for target in (
        {"season_number": 1, "number": 2, "ids": {"tvdb": 100}},
        {"season_number": 1, "number": 1, "ids": {"tvdb": 101}},
    ):
        row = {"show": {"ids": {"tvdb": 99}}, "episode": target}
        plan = plan_sync(data, [], [row], [], [])
        assert not plan.library["shows"]
        assert any("conflict" in note for note in plan.notes)
    row = {
        "show": {"ids": {"tvdb": 99}},
        "season_number": 1,
        "number": 1,
        "ids": {"tvdb": 100},
    }
    assert not plan_sync(data, [], [row], [], []).library["shows"]


def test_cropped_resolution_uses_corroborated_quality_tier():
    from arr2wetrakr.planner import _metadata

    def resolution(dimensions, tier, scan="Progressive"):
        return _metadata(
            {
                "mediaInfo": {"resolution": dimensions, "scanType": scan},
                "quality": {"quality": {"resolution": tier}},
            }
        ).get("resolution")

    assert resolution("1920x800", 1080) == "hd_1080p"
    assert resolution("3840x1600", 2160) == "uhd_4k"
    assert resolution("1920x800", 1080, "Interlaced") == "hd_1080i"
    assert resolution("1280x800", 1080) is None
    assert resolution("1920x400", 1080) is None
    assert resolution("1920x800", 2160) is None
    assert resolution("1920x800", 1080, "") is None
    assert resolution("3840x1600", 2160, "Interlaced") is None
    assert resolution("3840x1600", 2160, "") is None


def test_missing_monitored_special_plans_show_and_unmonitored_does_not():
    show = {"id": 1, "tvdbId": 99, "monitored": True}
    special = {"seriesId": 1, "seasonNumber": 0, "episodeNumber": 4, "monitored": True}
    assert plan_sync(
        inventory(series=[show], episodes=[special]), [], [], [], []
    ).tracking["shows"]
    special["monitored"] = False
    assert not plan_sync(
        inventory(series=[show], episodes=[special]), [], [], [], []
    ).tracking["shows"]


def test_existing_copy_keys_preserve_non_owned_and_user_edited_copies():
    data = inventory(
        movies=[{"id": 1, "tmdbId": 1, "movieFileId": 10}],
        movie_files=[{"id": 10}],
        series=[{"id": 2, "tvdbId": 2}],
        episodes=[
            {"seriesId": 2, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 20}
        ],
        episode_files=[{"id": 20}],
    )
    planned = plan_sync(data, [], [], [], [])
    movie_key = planned.library["movies"][0]["copy_key"]
    show_key = planned.library["shows"][0]["copy_key"]
    movies = [
        {
            "ids": {"tmdb": 1},
            "library": {"copies": [{"copy_key": movie_key, "ownership": "wanted"}]},
        }
    ]
    episodes = [
        {
            "show": {"ids": {"tvdb": 2}},
            "season_number": 1,
            "number": 1,
            "library": {"copy_key": show_key, "ownership": "ordered"},
        }
    ]
    original = deepcopy((movies, episodes))
    plan = plan_sync(
        data, [], [], [], [], library_all_movies=movies, library_all_episodes=episodes
    )
    assert plan.library == {"movies": [], "shows": []}
    assert (movies, episodes) == original
    assert sum("copy key" in note for note in plan.notes) == 2


def test_owned_managed_show_accepts_new_episodes_without_changing_copy_fields():
    data = inventory(
        series=[{"id": 2, "tvdbId": 2}],
        episodes=[
            {"seriesId": 2, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 20},
            {"seriesId": 2, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": 20},
        ],
        episode_files=[{"id": 20}],
    )
    key = plan_sync(data, [], [], [], []).library["shows"][0]["copy_key"]
    owned = [
        {
            "show": {"ids": {"tvdb": 2}},
            "season_number": 1,
            "number": 1,
            "library": {
                "copy_key": key,
                "ownership": "owned",
                "digital_source": "jellyfin",
            },
        }
    ]
    plan = plan_sync(
        data, [], owned, [], [], library_all_episodes=owned, digital_source="plex"
    )
    assert plan.library["shows"] == [
        {
            "ids": {"tvdb": 2},
            "copy_key": key,
            "seasons": [{"number": 1, "episodes": [{"number": 2}]}],
        }
    ]
