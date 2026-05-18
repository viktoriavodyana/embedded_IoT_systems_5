from csv import reader
from datetime import datetime

Z_BASELINE = -1000


def classify_road_state(z: float) -> str:
    deviation = abs(z - Z_BASELINE)
    if deviation < 30:
        return "good"
    elif deviation < 80:
        return "small pits"
    elif deviation < 150:
        return "bump"
    else:
        return "pothole"


class FileDatasource:
    def __init__(self, accelerometer_filename: str, gps_filename: str) -> None:
        self.accelerometer_filename = accelerometer_filename
        self.gps_filename = gps_filename
        self._acc_file = None
        self._gps_file = None
        self._acc_reader = None
        self._gps_reader = None

    def startReading(self) -> None:
        self._acc_file = open(self.accelerometer_filename, "r")
        self._gps_file = open(self.gps_filename, "r")
        self._acc_reader = reader(self._acc_file)
        self._gps_reader = reader(self._gps_file)
        next(self._acc_reader)
        next(self._gps_reader)

    def stopReading(self) -> None:
        if self._acc_file:
            self._acc_file.close()
        if self._gps_file:
            self._gps_file.close()
        self._acc_file = None
        self._gps_file = None

    def read(self) -> dict:
        try:
            acc_row = next(self._acc_reader)
            gps_row = next(self._gps_reader)
        except StopIteration:
            self._acc_file.seek(0)
            self._gps_file.seek(0)
            next(self._acc_reader)
            next(self._gps_reader)
            acc_row = next(self._acc_reader)
            gps_row = next(self._gps_reader)

        x = float(acc_row[0].strip())
        y = float(acc_row[1].strip())
        z = float(acc_row[2].strip())
        lon = float(gps_row[0].strip())
        lat = float(gps_row[1].strip())

        return {
            "lat":        lat,
            "lon":        lon,
            "road_state": classify_road_state(z),
            "timestamp":  datetime.now().isoformat(),
            "x": x,
            "y": y,
            "z": z,
        }

    def read_all(self) -> list:
        results = []
        self._acc_file.seek(0)
        self._gps_file.seek(0)
        next(self._acc_reader)
        next(self._gps_reader)
        while True:
            try:
                acc_row = next(self._acc_reader)
                gps_row = next(self._gps_reader)
            except StopIteration:
                break
            x = float(acc_row[0].strip())
            y = float(acc_row[1].strip())
            z = float(acc_row[2].strip())
            lon = float(gps_row[0].strip())
            lat = float(gps_row[1].strip())
            results.append({
                "lat":        lat,
                "lon":        lon,
                "road_state": classify_road_state(z),
                "timestamp":  datetime.now().isoformat(),
                "x": x,
                "y": y,
                "z": z,
            })
        return results
