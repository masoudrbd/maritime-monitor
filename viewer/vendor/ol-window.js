import Map from "ol/Map";
import View from "ol/View";
import Overlay from "ol/Overlay";
import TileLayer from "ol/layer/Tile";
import VectorLayer from "ol/layer/Vector";
import ImageLayer from "ol/layer/Image";
import XYZ from "ol/source/XYZ";
import VectorSource from "ol/source/Vector";
import ImageStatic from "ol/source/ImageStatic";
import ImageCanvas from "ol/source/ImageCanvas";
import GeoJSON from "ol/format/GeoJSON";
import Feature from "ol/Feature";
import Point from "ol/geom/Point";
import Polygon from "ol/geom/Polygon";
import MultiPolygon from "ol/geom/MultiPolygon";
import LineString from "ol/geom/LineString";
import LinearRing from "ol/geom/LinearRing";
import {
  fromLonLat,
  toLonLat,
  transformExtent,
  transform,
  get as getProjection,
  getPointResolution
} from "ol/proj";
import { register } from "ol/proj/proj4";
import { getCenter, getWidth, getHeight, containsCoordinate, boundingExtent } from "ol/extent";
import ScaleLine from "ol/control/ScaleLine";
import Attribution from "ol/control/Attribution";
import { defaults as defaultControls } from "ol/control/defaults";
import { defaults as defaultInteractions } from "ol/interaction/defaults";
import MouseWheelZoom from "ol/interaction/MouseWheelZoom";
import { Style, Fill, Stroke, Circle as CircleStyle, Text } from "ol/style";
import { unByKey } from "ol/Observable";
import { getRenderPixel } from "ol/render";
import { getVectorContext } from "ol/render";

window.ol = {
  Map,
  View,
  Overlay,
  Feature,
  layer: { Tile: TileLayer, Vector: VectorLayer, Image: ImageLayer },
  source: { XYZ, Vector: VectorSource, ImageStatic, ImageCanvas },
  format: { GeoJSON },
  geom: { Point, Polygon, MultiPolygon, LineString, LinearRing },
  proj: {
    fromLonLat,
    toLonLat,
    transformExtent,
    transform,
    get: getProjection,
    getPointResolution,
    proj4: { register }
  },
  extent: { getCenter, getWidth, getHeight, containsCoordinate, boundingExtent },
  control: { ScaleLine, Attribution, defaults: defaultControls },
  interaction: { defaults: defaultInteractions, MouseWheelZoom },
  style: { Style, Fill, Stroke, Circle: CircleStyle, Text },
  Observable: { unByKey },
  render: { getRenderPixel, getVectorContext }
};
