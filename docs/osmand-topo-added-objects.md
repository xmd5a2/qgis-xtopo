# Добавленные объекты OsmAnd Topo

Текстовая таблица: до какого масштаба виден каждый объект и его подпись.

## Туризм, проживание и придорожные объекты

Добавлен 21 слой:

- 17 точечных: `bus_station`, `tourism=viewpoint`, `highway=trailhead`,
  `tourism=information` (отдельно `information=guidepost`), `artwork`,
  `museum`, `zoo`, `aquarium`, `theme_park`, `hotel`, `hostel`,
  `guest_house`, `motel`, `apartment`, `caravan_site`, `camp_pitch`;
- 4 линейных: `ladder=yes`, `ford=stepping_stones`, `highway=raceway`,
  `highway=escape`.

`tourism=cabin` отдельного слоя не получил: он добавлен в запрос
`wilderness_hut.txt` и рисуется значком укрытия с теми же диапазонами.

| Объект | Тег OSM | Значок / линия | Подпись |
|---|---|---|---|
| Автобусная станция | `amenity=bus_station` | до 1:30 000 | до 1:20 000 |
| Смотровая площадка | `tourism=viewpoint` | до 1:20 000 | до 1:15 000 |
| Начало маршрута | `highway=trailhead` | до 1:50 000 | до 1:30 000 |
| Информация | `tourism=information` | до 1:30 000 | до 1:15 000 |
| Указатель | `tourism=information` + `information=guidepost` | до 1:30 000 | до 1:20 000 |
| Арт-объект | `tourism=artwork` | до 1:15 000 | до 1:15 000 |
| Музей | `tourism=museum` | до 1:30 000 | до 1:30 000 |
| Зоопарк | `tourism=zoo` | до 1:30 000 | до 1:30 000 |
| Аквариум | `tourism=aquarium` | до 1:30 000 | до 1:30 000 |
| Тематический парк | `tourism=theme_park` | до 1:30 000 | до 1:30 000 |
| Гостиница | `tourism=hotel` | до 1:50 000 | до 1:30 000 |
| Хостел | `tourism=hostel` | до 1:50 000 | до 1:30 000 |
| Гостевой дом | `tourism=guest_house` | до 1:50 000 | до 1:30 000 |
| Мотель | `tourism=motel` | до 1:50 000 | до 1:30 000 |
| Апартаменты | `tourism=apartment` | до 1:50 000 | до 1:30 000 |
| Кемпинг для автодомов | `tourism=caravan_site` | до 1:50 000 | до 1:30 000 |
| Палаточное место | `tourism=camp_pitch` | до 1:50 000 | до 1:50 000 |
| Домик | `tourism=cabin`, в слое `wilderness hut` | до 1:130 000 | до 1:20 000 |
| Лестница | `ladder=yes` | до 1:30 000 | до 1:20 000 |
| Камешки через брод | `ford=stepping_stones` | до 1:20 000 | до 1:20 000 |
| Гоночная трасса | `highway=raceway` | до 1:70 000 | до 1:20 000 |
| Аварийный съезд | `highway=escape` | до 1:130 000 | до 1:20 000 |

«До 1:N» — объект виден на 1:N и крупнее. Подписи включаются не позже
значка. У линейных слоёв общее правило подписи — до 1:20 000.

## Остановки, энергетика и геология

Добавлено 14 слоёв: 10 точечных и 4 площадных.

| Объект | Тег OSM | Значок / заливка | Подпись |
|---|---|---|---|
| Автобусная остановка | `highway=bus_stop`, `public_transport=platform` (узлы) | до 1:20 000 | до 1:15 000 |
| Трамвайная остановка | `railway=tram_stop` | до 1:20 000 | до 1:15 000 |
| Платформа | `public_transport=platform` (площади) | заливка `#bababa` под зданиями, до 1:30 000 | — |
| Генератор | `power=generator` (узлы) | до 1:30 000 | до 1:20 000 |
| Генератор (площадка) | `power=generator` (площади) | до 1:130 000, по площади как электростанция | — |
| Мачта | `man_made=mast` | до 1:50 000 | до 1:30 000 |
| Портал ЛЭП | `power=portal` | до 1:15 000 | — |
| Столб | `man_made=utility_pole` | до 1:15 000 | — |
| Колесо обозрения | `attraction=big_wheel` | до 1:30 000 | до 1:20 000 |
| Причал | `harbour=yes` | до 1:30 000 | до 1:30 000 |
| Обнажение | `geological=outcrop` (узлы) | до 1:20 000 | до 1:15 000 |
| Обнажение (площадка) | `geological=outcrop` (площади) | до 1:50 000 | — |
| Палеонтологический объект | `geological=palaeontological_site` | до 1:30 000 | до 1:20 000 |
| Лавовое поле | `geological=volcanic_lava_field` | штриховка до 1:300 000 и далее | — |

`geological=moraine` отдельного слоя не получил: он добавлен в запрос
`scree.txt` и рисуется штриховкой осыпей. `leisure=swimming_pool` добавлен
в `water.txt` и рисуется как вода.

## Значки

Значки взяты из Topo-стиля OsmAnd (`osmandapp/OsmAnd-resources`,
`rendering_styles/topo.render.xml`), приведены к чёрному силуэту. Правила
вытеснения значков, маски и подписи работают так же, как у остальных POI
проекта; линейные слои в вытеснении не участвуют.
