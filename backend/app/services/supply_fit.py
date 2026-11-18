"""공고 유형별 신청 가능성 (임대 자격 + 특별공급·신청 방식 배지).

청약홈·LH·SH 의 주택 유형은 진단의 '관심 주거 유형' 4묶음(supply_group)보다 훨씬 잘게 나뉘고, 묶음 안에서도
신청 자격이 크게 다르다 (예: 공공임대 안의 영구임대=수급자, 행복주택=청년·신혼, 국민임대=소득 70%).
그래서 사용자는 4묶음만 고르고, 세부 자격은 여기서 공고마다 판정해 '가능성'으로 보여 준다.

결과: fit = "자격 가능" | "확인 필요" | "대상 아님" | None(분양처럼 1순위 판정으로 충분한 경우)
      notes = 판정 사유, badges = 특별공급·신청 방식 안내

기준 값은 2025년 도시근로자 가구원수별 월평균소득(서울주거포털 SH 안내의 70%·120% 표에서 환산)과
2025년 기준 중위소득을 쓴다. 실제 자격은 공고마다(적용 연도·면적·계층) 다르므로 화면에는 '가능성'으로만 안내한다.
"""

from dataclasses import dataclass
from datetime import date

from app.services.supply_group import supply_group

BASIS_YEAR = 2025
# 도시근로자 가구원수별 월평균소득 100% (원). 5인 이상은 5인 값을 쓴다.
URBAN_MONTHLY = {1: 3_813_363, 2: 6_109_301, 3: 8_168_429, 4: 8_802_201, 5: 9_326_986}
# 기준 중위소득 100% (원/월, 2025)
MEDIAN_MONTHLY = {1: 2_392_013, 2: 3_932_658, 3: 5_025_353, 4: 6_097_773, 5: 7_108_192}
TOTAL_ASSET_LIMIT = 345_000_000  # 국민임대·행복주택(신혼) 총자산 한도 (원)
YOUTH_ASSET_LIMIT = 251_000_000  # 행복주택 청년 총자산 한도
CAR_LIMIT = 45_420_000  # 자동차 가액 한도 (국민임대·행복주택 등)

# 화면의 소득 구간 (연, 원) → 범위. 저장 값은 구간 가운데 금액이라 그 값이 속한 구간을 찾는다.
INCOME_BANDS = ((0, 30_000_000), (30_000_000, 50_000_000), (50_000_000, 70_000_000), (70_000_000, 100_000_000), (100_000_000, None))

FIT_OK, FIT_CHECK, FIT_NO = "자격 가능", "확인 필요", "대상 아님"
WELFARE_YES = {"생계·의료급여 수급자", "주거급여 수급자", "차상위계층"}


@dataclass
class Person:
    house_count: int | None
    age: int | None
    married: bool | None
    newlywed: bool | None
    first_time: bool | None
    minor_children: int | None
    annual_income: int | None
    cash: int | None
    household_size: int | None
    welfare: str | None  # 아니요 / 생계·의료급여 수급자 / 주거급여 수급자 / 차상위계층 / 잘 모르겠어요
    real_estate: int | None = None  # 아래 넷 중 하나라도 있으면 '자산 상세 입력'
    car: int | None = None
    other_financial: int | None = None
    debt: int | None = None

    @property
    def asset_detail(self) -> bool:
        return any(v is not None for v in (self.real_estate, self.car, self.other_financial, self.debt))

    @property
    def total_assets(self) -> int | None:
        """총자산 = 현금 + 부동산 + 자동차 + 기타 금융자산 - 부채 (상세 입력이 없으면 None)."""
        if not self.asset_detail:
            return None
        return (self.cash or 0) + (self.real_estate or 0) + (self.car or 0) + (self.other_financial or 0) - (self.debt or 0)


def person_from_user(user, today: date | None = None) -> Person:
    today = today or date.today()
    birth = getattr(user, "birth_date", None)
    age = None if birth is None else today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    income = getattr(user, "annual_income", None)
    cash = getattr(user, "available_assets", None)
    return Person(
        house_count=getattr(user, "house_count", None),
        age=age,
        married=getattr(user, "is_married", None),
        newlywed=getattr(user, "is_newlywed", None),
        first_time=getattr(user, "is_first_time_buyer", None),
        minor_children=getattr(user, "minor_children", None),
        annual_income=None if income is None else int(income),
        cash=None if cash is None else int(cash),
        household_size=getattr(user, "household_size", None),
        welfare=getattr(user, "welfare_status", None),
        real_estate=_int(getattr(user, "real_estate_value", None)),
        car=_int(getattr(user, "car_value", None)),
        other_financial=_int(getattr(user, "other_financial_assets", None)),
        debt=_int(getattr(user, "debt_amount", None)),
    )


def _int(v):
    return None if v is None else int(v)


def _income_range(annual: int | None):
    if annual is None:
        return None
    for low, high in INCOME_BANDS:
        if annual >= low and (high is None or annual <= high):
            return low, high
    return None


def _income_vs(person: Person, pct: float, table=URBAN_MONTHLY, single_bonus: bool = True):
    """소득이 기준(가구원수별 월평균 × pct) 안인가 → True / False / None(모름·경계).
    1인 +20%p, 2인 +10%p 가산(국민임대·행복주택 등 도시근로자 기준에서 쓰는 방식)."""
    size = person.household_size
    band = _income_range(person.annual_income)
    if not size or band is None:
        return None
    rate = pct + ((0.2 if size == 1 else 0.1 if size == 2 else 0) if single_bonus else 0)
    limit = table[min(size, 5)] * rate * 12
    low, high = band
    if high is not None and high <= limit:
        return True
    if low > limit:
        return False
    return None


def _no_house(person: Person):
    if person.house_count is None:
        return None
    return person.house_count == 0


def _won(n: int) -> str:
    return f"{n / 100_000_000:.2f}억 원".replace(".00억", "억") if n >= 100_000_000 else f"{n // 10_000:,}만 원"


def _combine(checks: list[tuple[bool | None, str]]):
    """각 조건 (충족 여부, 설명) → 하나라도 False 면 대상 아님, 모름이 있으면 확인 필요."""
    fails = [msg for ok, msg in checks if ok is False]
    unknown = [msg for ok, msg in checks if ok is None]
    if fails:
        return FIT_NO, fails
    if unknown:
        return FIT_CHECK, unknown
    return FIT_OK, [msg for _, msg in checks]


def _income_note(pct: float, base: str = "도시근로자 월평균소득") -> str:
    return f"소득 {base} {int(pct * 100)}% 이하 ({BASIS_YEAR}년 기준)"


def asset_check(person: Person, limit: int) -> tuple[bool | None, str]:
    """총자산·자동차 기준. 자산을 자세히 입력했으면 총자산(현금+부동산+자동차+기타 금융-부채)으로 정확히,
    아니면 현금만으로는 확정할 수 없어 한도를 넘을 때만 '대상 아님', 그 밖에는 '확인 필요'로 둔다."""
    rule = f"총자산 {_won(limit)} 이하 · 자동차 {_won(CAR_LIMIT)} 이하"
    total = person.total_assets
    if total is not None:
        if person.car is not None and person.car > CAR_LIMIT:
            return False, f"자동차 가액 {_won(person.car)} — 한도 {_won(CAR_LIMIT)} 초과"
        if total > limit:
            return False, f"총자산 약 {_won(max(total, 0))} — 한도 {_won(limit)} 초과"
        return True, f"총자산 약 {_won(max(total, 0))} ({rule})"
    if person.cash is not None and person.cash > limit:
        return False, f"현금만 {_won(person.cash)}로 {rule} 초과"
    return None, f"{rule} — 진단에서 부동산·자동차·부채를 입력하면 정확히 판정해요"


def judge_rental(person: Person, supply_type: str) -> tuple[str, list[str]]:
    t = supply_type or ""
    no_house = (_no_house(person), "무주택 세대구성원")
    youth = person.age is not None and 19 <= person.age <= 39
    newly = bool(person.newlywed) or (person.married and person.minor_children not in (None, 0))
    welfare = person.welfare in WELFARE_YES if person.welfare and person.welfare != "잘 모르겠어요" else None
    cash_ok = lambda limit: asset_check(person, limit)  # noqa: E731

    if "영구임대" in t:
        if welfare is True:
            if _no_house(person) is False:
                return FIT_NO, ["무주택 세대구성원만 신청할 수 있어요"]
            return FIT_OK, ["수급자·차상위 등 우선 대상", "무주택 세대구성원"]
        if welfare is False:
            return FIT_NO, ["영구임대는 생계·의료급여 수급자, 차상위, 국가유공자, 장애인 등이 대상이에요"]
        return FIT_CHECK, ["수급자·차상위 여부를 진단에서 알려 주면 판정할 수 있어요"]

    if "행복주택" in t:
        target = youth or newly or welfare is True or (person.age is not None and person.age >= 65)
        if not target:
            who = (False if person.age is not None else None, "청년(만 19~39세)·신혼부부·고령자(만 65세 이상)·주거급여 수급자 대상")
        else:
            who = (True, "청년" if youth else "신혼부부" if newly else "고령자·수급자 계층")
        limit = YOUTH_ASSET_LIMIT if youth and not newly else TOTAL_ASSET_LIMIT
        return _combine([who, no_house, (_income_vs(person, 1.0), _income_note(1.0)), cash_ok(limit)])

    if "통합공공임대" in t:
        return _combine([no_house, (_income_vs(person, 1.5, MEDIAN_MONTHLY, single_bonus=False), _income_note(1.5, "기준 중위소득")), cash_ok(TOTAL_ASSET_LIMIT)])

    if "국민임대" in t:
        return _combine([no_house, (_income_vs(person, 0.7), _income_note(0.7)), cash_ok(TOTAL_ASSET_LIMIT)])

    if "장기전세" in t:
        return _combine([no_house, (_income_vs(person, 1.0), _income_note(1.0) + " · 큰 면적은 120~150%"), cash_ok(TOTAL_ASSET_LIMIT)])

    if "공공임대" in t:  # 5·10년, 6년 공공임대
        return _combine([no_house, (_income_vs(person, 1.0), _income_note(1.0)), cash_ok(TOTAL_ASSET_LIMIT)])

    if any(k in t for k in ("매입임대", "전세임대", "집주인임대")):
        if _no_house(person) is False:
            return FIT_NO, ["무주택 세대구성원만 신청할 수 있어요"]
        if welfare is True:
            return FIT_OK, ["수급자·차상위 등 1순위 대상"]
        if youth or newly:
            return FIT_CHECK, ["청년·신혼부부형 공고면 신청할 수 있어요 (소득·자산 기준은 공고 확인)"]
        return FIT_CHECK, ["수급자·차상위·한부모 등 우선 공급이라 공고의 대상 계층을 확인하세요"]

    if "공공지원민간임대" in t or supply_group(t) == "민간임대":
        if _no_house(person) is False:
            return FIT_CHECK, ["일반공급은 무주택 세대구성원 우선 · 공고 확인"]
        if "공공지원" in t:
            return FIT_OK, ["일반공급은 소득과 관계없이 무주택이면 신청 가능", "특별공급(청년·신혼 등)은 소득 120% 이하"]
        return FIT_CHECK, ["민간임대는 사업자마다 자격이 달라요 · 공고 확인"]

    return FIT_CHECK, ["임대 유형별 자격은 공고문에서 확인하세요"]


def badges_for_sale(person: Person, supply_type: str, special_count: int | None) -> tuple[str | None, list[str], list[str]]:
    """분양: 신청 방식·특별공급 가능성 배지. 신혼희망타운은 신혼부부 대상이라 자격도 같이 본다."""
    t = supply_type or ""
    badges: list[str] = []
    if any(k in t for k in ("무순위", "임의공급", "재공급")):
        return None, [], ["통장 없이 신청"]
    fit, notes = None, []
    if "신혼희망" in t:
        if person.married is False:
            fit, notes = FIT_NO, ["신혼희망타운은 신혼부부(혼인 7년 이내)·예비신혼부부·한부모 가족 대상이에요"]
        elif person.newlywed or person.married:
            fit, notes = FIT_CHECK, ["신혼부부 대상 · 혼인 7년 이내인지, 소득·자산 기준은 공고 확인"]
    if special_count == 0:
        return fit, notes, badges
    if person.first_time and _no_house(person) is not False:
        badges.append("생애최초 특공")
    if person.newlywed:
        badges.append("신혼부부 특공")
    if (person.minor_children or 0) >= 2:
        badges.append("다자녀 특공")
    if "국민" in t and person.age is not None and 19 <= person.age <= 39 and person.married is False and _no_house(person):
        badges.append("청년 특공")
    return fit, notes, badges


def judge_listing(person: Person, supply_type: str | None, special_count: int | None = None) -> tuple[str | None, list[str], list[str]]:
    group = supply_group(supply_type)
    if group in ("공공임대", "민간임대"):
        fit, notes = judge_rental(person, supply_type or "")
        return fit, notes, []
    if group in ("공공분양", "민간분양"):
        return badges_for_sale(person, supply_type or "", special_count)
    return None, [], []
