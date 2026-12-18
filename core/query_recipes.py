from dataclasses import dataclass, field

from . import field_subset


@dataclass
class Recipe:
    steps: list = field(default_factory=list)


def step(operation, **params):
    return operation, params


def save(suffix="", layer_name=None, target_crs=None, fields=None):
    return step(
        "save", suffix=suffix, layer_name=layer_name,
        target_crs=target_crs, fields=fields,
    )


def load(name):
    return step("load", name=name)


def fix(extension=None):
    return step("fix", extension=extension)


def dissolve(field=None):
    return step("dissolve", field=field)


def singleparts():
    return step("singleparts")


def simplify(tolerance):
    return step("simplify", tolerance=tolerance)


def smooth(iterations=5, offset=0.25, max_angle=180):
    return step("smooth", iterations=iterations, offset=offset, max_angle=max_angle)


def buffer(distance, dissolve_parts=False):
    return step("buffer", distance=distance, dissolve=dissolve_parts)


def centroid():
    return step("centroid")


def polygonstolines():
    return step("polygonstolines")


def explode():
    return step("explode")


def reproject(target_crs="EPSG:3857"):
    return step("reproject", target_crs=target_crs)


def difference(overlay):
    return step("difference", overlay=overlay)


def intersection(overlay):
    return step("intersection", overlay=overlay)


def merge(layers):
    return step("merge", layers=layers)


def label_axis(main_flow=False, named_only=False):
    """Линия подписи вдоль формы; main_flow — концы по длине фигуры.

    named_only — считать линии только для объектов с именем.  Линия нужна
    только для подписи, а безымянный объект подписать нечем.  Слои
    подписей в шаблоне к тому же препятствие для чужих подписей, и
    безымянная линия не просто бесполезна: она закрывает место соседним
    названиям.  У леса и ледников это ещё и десятки секунд на слой.
    """
    return step("label_axis", main_flow=main_flow, named_only=named_only)


def orient_rings():
    """Кольца полигонов против часовой стрелки, дырки — по часовой.

    Шаблон ставит названия регионов вдоль ``boundary($geometry)`` слева
    от линии. Направление кольца в OSM произвольно, поэтому без
    нормализации подпись может оказаться снаружи полигона.
    """
    return step("orient_rings")


def split_layer(fields=None):
    return step("split_layer", fields=fields)


def store_highway_integrity():
    """Дописывает highway_integrity в уже сохранённый слой."""
    return step("highway_integrity")


def store_oneway():
    """Приводит oneway к yes/no и запоминает разворот."""
    return step("oneway")


def normalize_lifecycle(base_keys):
    """Переносит ``abandoned:key``/``disused:key`` в поля стиля."""
    return step("lifecycle", keys=tuple(base_keys))


def pack_roads():
    """Сливает именованные дороги и пакует безымянные по тайлам."""
    return step("pack_roads")


def linestopolygons(drop_others=False, optional=False):
    return step(
        "linestopolygons", drop_others=drop_others, optional=optional
    )


RECIPES = {
    "water": Recipe([
        # fix() после singleparts страхует от самопересечений dissolve:
        # native:difference пропускает такой объект как ошибочный.
        fix(), save(fields="water"), dissolve(), singleparts(), fix(),
        save("_dissolved", fields="water"),
    ]),
    "water_intermittent": Recipe([
        fix(), save(), dissolve(), singleparts(), fix(), save("_dissolved"),
    ]),
    "industrial": Recipe([save(fields="industrial")]),
    "bare_rock": Recipe([
        # В OSM встречаются самопересекающиеся мультиполигоны.
        fix(), save(),
    ]),
    "scree": Recipe([
        fix(), save(),
    ]),
    "allotments": Recipe([
        # dissolve собирает площади в один контур и может получить
        # самопересечения: дальше по слою считают площади.
        fix(), save(), load("allotments"), dissolve(), singleparts(),
        save("_dissolved"),
        load("allotments"), buffer(0.001), dissolve(), singleparts(),
        save("_buffered_dissolved"),
    ]),
    "water_without_riverbanks": Recipe([
        # В OSM встречаются самопересекающиеся водные полигоны; без fix()
        # native:difference отбрасывает их и роняет слои river/canal целиком.
        fix(), save(),
    ]),
    "river": Recipe([
        difference("water_without_riverbanks"), save(), simplify(0.001), smooth(), save("_smoothed"),
    ]),
    "river_intermittent": Recipe([
        difference("water_without_riverbanks"), save(), simplify(0.001), smooth(), save("_smoothed"),
    ]),
    "canal": Recipe([
        difference("water_without_riverbanks"), save(layer_name="canal_diff"),
        simplify(0.001), smooth(), save("_smoothed"),
    ]),
    "canal_intermittent": Recipe([
        difference("water_without_riverbanks"), save(layer_name="canal_intermittent_diff"),
        simplify(0.001), smooth(), save("_smoothed"),
    ]),
    "stream_intermittent": Recipe([
        difference("water_dissolved"), save(),
    ]),
    "stream": Recipe([
        difference("water_dissolved"), save(), smooth(), save("_smoothed"),
        # stream_drying пересобирает _merged после обрезки, сохраняя
        # dry_rank у отдельных участков; здесь остаётся запасной вариант.
        load("stream"), merge(["stream_intermittent"]), save("_merged"),
    ]),
    "admin_level_2": Recipe([
        # Сырые границы из OSM бывают с самопересечениями, а
        # native:polygonstolines отказывается их обрабатывать.
        fix(), polygonstolines(), save("_lines"),
        dissolve(), singleparts(), save("_dissolved"),
    ]),
    "admin_level_4": Recipe([
        fix(), polygonstolines(), save("_lines"),
        difference("admin_level_2_dissolved"),
        dissolve(), singleparts(), save("_proc"),
    ]),
    "admin_level_2_relation": Recipe([save(), orient_rings()]),
    "admin_level_4_relation": Recipe([save(), orient_rings()]),
    "railway_all": Recipe([
        save(), explode(), reproject(), save("_exploded"), pack_roads(),
    ]),
    "ridge": Recipe([
        save(), explode(), reproject(), save("_exploded"),
        simplify(0.0007), smooth(10), dissolve("name"), save("_simpl_smoothed"),
    ]),
    "power_line": Recipe([
        dissolve(), singleparts(), save("_dissolved"),
    ]),
    "highway_main_bridge": Recipe([
        save(), fix(), centroid(), save("_centroids"),
        load("highway_main_bridge"), fix(),
        dissolve(["highway", "access", "living_street"]), singleparts(),
        fix(), save("_dissolved"), store_highway_integrity(),
    ]),
    "building": Recipe([
        save(fields="building"), normalize_lifecycle(("building",)),
    ]),
    "highway_main": Recipe([
        split_layer(fields="highway_main"), store_highway_integrity(),
        store_oneway(), pack_roads(),
    ]),
    "highway_main_tunnel": Recipe([
        save(), store_highway_integrity(), store_oneway(),
    ]),
    "bridge_area": Recipe([
        save(), store_highway_integrity(),
    ]),
    "track": Recipe([
        save(fields="track"), store_highway_integrity(), pack_roads(),
    ]),
    "path": Recipe([
        save(fields="path"), pack_roads(),
    ]),
    "places_main": Recipe([
        save(fields="places_main"),
    ]),
    "places_main_major": Recipe([
        save(fields="places_main"),
    ]),
    "peak": Recipe([
        save(fields="peak"),
    ]),
    "waterfall": Recipe([
        save(), fix(), polygonstolines(), save("_lines"),
        load("waterfall"), fix(), centroid(), save("_centroids"),
    ]),
    "weir": Recipe([
        save(), fix(), polygonstolines(), save("_lines"),
        load("weir"), fix(), centroid(), save("_centroids"),
    ]),
    "mountain_pass": Recipe([
        # Слой остаётся в EPSG:4326: значки всех POI считаются в одной
        # системе координат, иначе расстояния вытеснения не совпадают с
        # max_distance в градусах.
        save(),
    ]),
    "building_train_station": Recipe([
        fix(), centroid(), reproject(), save("_reproj"),
    ]),
    "place_locality_node": Recipe([
        difference("place_locality_way"), singleparts(),
        save("_diff", fields="place_locality_point"),
    ]),
    "island_node": Recipe([
        difference("island"), save(),
    ]),
    "military": Recipe([
        # dissolve может получить самопересечения — площади military
        # считаются по слою.
        fix(), save(), dissolve(), singleparts(), save("_dissolved"),
    ]),
    "mountain_area": Recipe([
        fix(), save(layer_name="mountain_area_fixed"),
    ]),
    "plateau": Recipe([
        # Шаблон показывает «plateau node» — узлы с тегом natural=plateau
        # (точки с названиями), поэтому исходный слой сохраняем отдельно,
        # до исправления геометрии.
        save(suffix="_original", layer_name="plateau"),
        fix(), save(layer_name="plateau_fixed"),
    ]),
    "glacier": Recipe([
        # Ледник — только замкнутый контур или мультиполигон: разомкнутые
        # way и прочую геометрию отбрасываем, иначе смешанный тип слоя
        # ломал его запись (полигоны сплющивались в линии).
        linestopolygons(drop_others=True), fix(), save(),
        polygonstolines(), save("_lines"), load("glacier"),
        label_axis(main_flow=True, named_only=True), save("_names"),
    ]),
    "bay_polygon": Recipe([
        # Слой подписей шаблон считает препятствием для чужих подписей,
        # поэтому безымянных объектов в нём быть не должно: иначе линия
        # без названия закрывает место соседним подписям.
        fix(), save(), polygonstolines(), save("_lines"), load("bay_polygon"),
        label_axis(named_only=True), save("_names"),
    ]),
    "wetland": Recipe([
        # Как и у залива: безымянная линия не должна быть препятствием.
        fix(), save(), polygonstolines(), save("_lines"), load("wetland"),
        label_axis(named_only=True), save("_names"),
    ]),
    "mud": Recipe([
        fix(), save(),
    ]),
    "wood": Recipe([
        # Лес подписывается внутри полигона (правила слоя wood в шаблоне),
        # поэтому линия подписи и её промежуточные линии не нужны.
        fix(), save(),
    ]),
    "strait": Recipe([
        # Шаблон ждёт два файла: strait.sqlite (исходные объекты — точки
        # проливов и линии) и strait_skel.sqlite (остовные линии
        # многоугольников проливов). Полигонов может не быть вовсе:
        # natural=strait обычно задан открытой линией или точкой. Тогда
        # рецепт заканчивается на уже сохранённом strait.sqlite.
        save(),
        linestopolygons(drop_others=True, optional=True), fix(),
        # Остов нужен только для подписи пролива: у слоя подписей в
        # шаблоне стоит obstacle="1", и линия без названия зря закрывала бы
        # место соседним подписям.
        label_axis(named_only=True), save("_skel"),
    ]),
    "coastline": Recipe([
        save(),
    ]),
    "monastery_christian": Recipe([
        # Базовый слой нужен до fix(): fixgeometries обнуляет коллекции
        # relation, и центроид восстанавливается по исходной геометрии.
        save(), fix(), centroid(), save("_centroids"), buffer(0.0025),
        save("_centroids_buffered"),
    ]),
    "place_of_worship_christian": Recipe([
        save(), fix(), centroid(), save("_centroids"),
        difference("monastery_christian_centroids_buffered"),
        singleparts(), save("_centroids_diff_parts"),
    ]),
    "place_of_worship_christian_ruins": Recipe([
        save(), fix(), centroid(), save("_centroids"),
        difference("monastery_christian_centroids_buffered"),
        singleparts(), save("_centroids_diff_parts"),
    ]),
    "ford": Recipe([
        save(), fix(), centroid(), save("_centroids"),
        load("ford"), fix(), buffer(0.006), dissolve("name"),
        centroid(), save("_buffered_dissolved_centroids"),
    ]),
    "railway_stop_names": Recipe([
        fix(), centroid(), save("_centroids"),
        load("railway_stop_names"), fix(), buffer(0.006),
        dissolve(["name", "monorail"]), centroid(), reproject(),
        save("_buffered_dissolved_centroids"),
    ]),
    "railway_station_icons": Recipe([
        # Значок ставится в точку самой станции: буферизация и растворение
        # по названию уводили его от рельсов, а теги подземной станции
        # терялись.  Готовый слой значков собирает core/station_icons.py.
        fix(), centroid(), save("_raw", fields="railway_station_icons"),
    ]),
    "barrier": Recipe([
        # Замкнутые барьеры GDAL/OSM может отнести к полигонам (например,
        # стена кладбища). Для слоя «barrier way» нужны линии: превращаем
        # полигоны в их контуры. Встречаются ещё мультиполигоны крепостных
        # стен с вложенными внешними контурами: без fix() QGIS отбрасывает
        # их как ошибочные. Слой смешанный (линии и полигоны), поэтому
        # промежуточный файл — GeoJSON: GeoPackage объявил бы его линейным
        # и предупредил о полигонах.
        fix(extension="geojson"), save(), polygonstolines(), save("_lines"),
    ]),
    "cliff": Recipe([
        # Замкнутое кольцо natural=cliff GDAL/OSM отдаёт полигоном, а
        # обрыв — линейный объект: контур кольца должен попасть в слой
        # линий и получить штриховку по всему периметру. Точки обрывов
        # остаются в cliff.sqlite для отдельного слоя «cliff point».
        # fix() здесь нельзя: native:fixgeometries разворачивает кольцо,
        # а сторона штриха задана направлением way (справа по ходу).
        # Валидные кольца конвертируются как есть; невалидные чинит
        # обычный однократный повтор шага при ошибке.
        save(), polygonstolines(), save("_lines"),
    ]),
    "railway_halt_icons": Recipe([
        fix(), buffer(0.004), dissolve("name"), centroid(),
        save("_buffered_dissolved_centroids"),
    ]),
    # Площадные дороги (highway=* с area=yes или area:highway=*) OSM рисует
    # замкнутым контуром, но драйвер отдаёт их линиями: слой с заливкой
    # такой контур не рисует. Замкнутые линии превращаем в полигоны.
    "island": Recipe([
        # Острова идут накладкой в ocean: битая геометрия роняет
        # растворение океана.
        fix(), save(),
    ]),
    "place_locality_way": Recipe([
        # Площадки населённых пунктов вычитаются из точек: битая
        # геометрия роняет вычитание.
        fix(), save(),
    ]),
    "highway_main_area": Recipe([
        linestopolygons(), fix(), save(), store_highway_integrity(),
    ]),
    "place_square_highway_area": Recipe([
        linestopolygons(), fix(), save(), store_highway_integrity(),
    ]),
    "aerialway_station": Recipe([
        fix(), buffer(0.004), dissolve("name"), centroid(),
        save("_buffered_dissolved_centroids"),
    ]),
}


# Слои, из которых берётся центр площади: значок рисуется в центре.
POINT_CENTROID = {
    "camp_site", "attraction", "ruins", "track_bridge", "aerodrome", "castle",
    "archaeological_site", "observatory", "picnic_site", "tower_cooling",
    "power_plant", "power_substation",
    "lighthouse", "rock", "stone",
    "place_of_worship_muslim", "place_of_worship_hindu", "place_of_worship_buddhist",
    "place_of_worship_shinto", "place_of_worship_jewish", "place_of_worship_taoist",
    "place_of_worship_sikh", "place_of_worship_other", "sinkhole_polygon",
    "alpine_hut", "wilderness_hut", "memorial", "monument", "tower_communication",
    "monastery_no_religion", "barrier_border_control", "cape", "chimney",
    "water_tower", "volcano", "volcano_dirt", "mineshaft", "mineshaft_abandoned",
    "bus_station", "trailhead",
    "big_wheel", "harbour", "outcrop", "palaeontological_site",
    "tourism_information", "tourism_guidepost", "tourism_hotel",
    "tourism_hostel", "tourism_guest_house", "tourism_motel",
    "tourism_apartment", "tourism_museum", "tourism_zoo",
    "tourism_aquarium", "tourism_viewpoint", "tourism_artwork",
    "tourism_theme_park", "tourism_caravan_site", "tourism_camp_pitch",
}
POINT_ONLY = {
    "peak", "hill", "spring", "water_point", "cave_entrance", "places_main",
    "place_admin_centre_6", "place_admin_centre_4", "place_admin_centre_2",
    "hunting_stand", "power_pole", "power_tower", "aerialway_pylon",
    "survey_point", "tree", "sinkhole", "bay_point",
}


def recipe_for(name):
    if name in RECIPES:
        return RECIPES[name]
    if name in POINT_CENTROID:
        # Базовый слой сохраняем до fix(): он должен остаться площадным,
        # а fixgeometries повышает тип до Multi*. Центроид считается уже
        # по исправленной геометрии — самопересечения роняли слой.
        return Recipe([save(), fix(), centroid(), save("_centroids")])
    if name in POINT_ONLY:
        return Recipe([save()])
    return Recipe([save()])


def source_fields(name):
    """Поля источника, которые нужны рецепту слоя.

    Объединение наборов ``fields`` из всех шагов: промежуточные операции
    читают те же поля, что и сохранение.  ``None`` — рецепт сохраняет
    слой без ограничения полей, и фильтровать источник нельзя: стиль
    может читать любое поле.
    """
    presets = []
    for _operation, params in recipe_for(name).steps:
        preset = params.get("fields")
        if preset in field_subset.PRESETS:
            presets.append(preset)
    if not presets:
        return None
    allowed = {"@id", "@type"} | set(field_subset.LABEL_FIELDS)
    for preset in presets:
        allowed.update(field_subset.PRESETS[preset])
    return frozenset(allowed)
