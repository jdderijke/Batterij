"""Tests van de rekenkern.

Waarom deze tests:
    De simulatie is alleen iets waard als de energie klopt. Deze tests draaien
    op een klein stuk verzonnen weer (geen netwerk nodig) en controleren de
    eigenschappen die in elk scenario moeten gelden: er verdwijnt geen energie,
    de batterij blijft binnen haar grenzen, en de architecturen gedragen zich
    zoals het ontwerp zegt.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from batsim.belasting import apparaat_kwh_per_jaar, basislast_kwh_per_jaar, huishoud_profiel
from batsim.config import Apparaat, Config, Huishouden
from batsim.data import importeer_onbalans, kwartier_naar_tijdstap
from batsim.huis import warmteverlies_w_per_k
from batsim.resultaat import in_bezit, investering
from batsim.simulatie import plan_handel, voer_uit, voorspel_premie, zonder_batterij


def _nepdata(dagen: int = 14, zomer: bool = True) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Maakt een paar weken weer en prijzen met een herkenbaar dagritme."""
    begin = "2025-06-01" if zomer else "2025-01-06"
    uren = pd.date_range(begin, periods=dagen * 24, freq="h", tz="UTC")
    uur = uren.hour.to_numpy()
    # Zon tussen 4 en 18 uur UTC, als een halve sinus.
    zon = np.clip(np.sin((uur - 4) / 14 * np.pi), 0, None) * (750.0 if zomer else 150.0)
    temp = (18.0 if zomer else 2.0) + 5.0 * np.sin((uur - 8) / 24 * 2 * np.pi)
    weer = pd.DataFrame({"temp_c": temp, "ghi_wm2": zon}, index=uren)
    # Goedkoop 's nachts en midden op de dag, duur in de ochtend en avond.
    prijs = 0.08 + 0.06 * np.cos((uur - 18) / 24 * 4 * np.pi)
    prijzen = pd.DataFrame({"prijs_eur_kwh": prijs}, index=uren)
    return weer, prijzen


def _cfg(**batterij) -> Config:
    """Geeft de standaardinstelling met een kwartierstap en aangepaste batterij."""
    cfg = Config()
    cfg.algemeen.tijdstap_min = 15
    for naam, waarde in batterij.items():
        setattr(cfg.batterij, naam, waarde)
    return cfg


@pytest.mark.parametrize("topologie", ["1x3", "3x1"])
@pytest.mark.parametrize("koppeling", ["ac", "hybride"])
@pytest.mark.parametrize("strategie", ["eigen_verbruik", "piek_shaving", "handel"])
def test_energiebalans(topologie, koppeling, strategie):
    """Wat erin gaat, komt eruit, blijft in de accu of is verlies - nooit winst."""
    weer, prijzen = _nepdata()
    cfg = _cfg(topologie=topologie, koppeling=koppeling, strategie=strategie)
    uit = voer_uit(cfg, weer, prijzen)
    r = uit.reeksen
    dt = uit.profielen.basis.dt_h

    erin = (r["zon"].sum() + r["net"].sum()) * dt
    verbruik = (r["huishouden"] + r["warmtepomp"] + r["auto"]).sum() * dt
    accu_erbij = (r["soc"].iloc[-1] - cfg.batterij.start_soc_pct) / 100.0 * cfg.batterij.capaciteit_kwh
    verlies = erin - verbruik - accu_erbij

    # Verlies is er altijd (omvormers, accu, stand-by), maar het blijft klein
    # tegenover wat er door de installatie gaat.
    assert verlies > 0
    assert verlies < 0.25 * (r["zon"].sum() * dt + verbruik)


@pytest.mark.parametrize("topologie", ["1x3", "3x1"])
def test_batterij_blijft_binnen_grenzen(topologie):
    """De laadtoestand komt nooit onder het minimum of boven het maximum."""
    weer, prijzen = _nepdata()
    cfg = _cfg(topologie=topologie, min_soc_pct=10.0, max_soc_pct=90.0)
    r = voer_uit(cfg, weer, prijzen).reeksen
    kolommen = ["soc"] + [k for k in r.columns if k.startswith("soc_l")]
    for kolom in kolommen:
        assert r[kolom].min() >= 10.0 - 1e-6
        assert r[kolom].max() <= 90.0 + 1e-6


def test_batterij_verlaagt_afname_en_kosten():
    """Met een batterij voor eigen verbruik gaat er minder over de meter."""
    weer, prijzen = _nepdata()
    cfg = _cfg(strategie="eigen_verbruik")
    met = voer_uit(cfg, weer, prijzen).kentallen
    zonder = voer_uit(zonder_batterij(cfg), weer, prijzen).kentallen
    assert met["afname_kwh"] < zonder["afname_kwh"]
    assert met["teruglevering_kwh"] < zonder["teruglevering_kwh"]
    assert met["kosten_eur"] < zonder["kosten_eur"]


def test_hybride_vangt_afgeregelde_zon_op():
    """Hybride: zon boven het omvormervermogen gaat de accu in, niet verloren."""
    weer, prijzen = _nepdata()
    cfg = _cfg(koppeling="hybride", omvormer_kw_per_fase=1.0, capaciteit_kwh=40.0)
    cfg.zon.velden[0].aantal_panelen = 24
    cfg.auto.aanwezig = False
    met = voer_uit(cfg, weer, prijzen).kentallen
    cfg.batterij.capaciteit_kwh = 0.5
    bijna_zonder = voer_uit(cfg, weer, prijzen).kentallen
    assert bijna_zonder["afgeregeld_kwh"] > 0
    assert met["afgeregeld_kwh"] < bijna_zonder["afgeregeld_kwh"]


def test_load_balancing_houdt_fasen_onder_de_zekering():
    """Met load balancing blijft elke fase onder de hoofdzekering."""
    weer, prijzen = _nepdata(zomer=False)
    cfg = _cfg(strategie="eigen_verbruik")
    cfg.aansluiting.hoofdzekering_a = 20.0
    uit_aan = voer_uit(cfg, weer, prijzen).kentallen
    cfg.aansluiting.loadbalancing_actief = False
    uit_uit = voer_uit(cfg, weer, prijzen).kentallen
    assert uit_uit["minuten_boven_zekering"] > 0
    assert uit_aan["minuten_boven_zekering"] < uit_uit["minuten_boven_zekering"]
    assert max(uit_aan["max_stroom_a"]) <= 20.0 + 1e-6


def test_laadpaal_buiten_de_load_balancing():
    """Doet de laadpaal niet mee, dan wordt zijn laden niet meer tegengehouden."""
    weer, prijzen = _nepdata(zomer=False)
    cfg = _cfg()
    cfg.batterij.aanwezig = False
    cfg.aansluiting.hoofdzekering_a = 20.0
    mee = voer_uit(cfg, weer, prijzen).kentallen
    cfg.aansluiting.lb_laadpaal = False
    niet_mee = voer_uit(cfg, weer, prijzen).kentallen
    assert mee["laden_beperkt_kwh"] > 0
    assert niet_mee["laden_beperkt_kwh"] == 0
    assert niet_mee["minuten_boven_zekering"] > mee["minuten_boven_zekering"]


def test_warmtepomp_in_de_load_balancing():
    """Een eenfasige warmtepomp op de fase van de kookplaat wijkt als hij meedoet."""
    weer, prijzen = _nepdata(zomer=False)
    cfg = _cfg()
    cfg.batterij.aanwezig = False
    cfg.auto.aanwezig = False
    cfg.aansluiting.hoofdzekering_a = 20.0
    cfg.warmtepomp.fase = 2
    niet_mee = voer_uit(cfg, weer, prijzen).kentallen
    cfg.aansluiting.lb_warmtepomp = True
    mee = voer_uit(cfg, weer, prijzen).kentallen
    assert niet_mee["max_stroom_a"][1] > 20.0
    assert mee["max_stroom_a"][1] <= 20.0
    # De warmte wordt later ingehaald: het huis blijft warm.
    assert mee["laagste_binnentemperatuur_c"] > cfg.huis.binnentemperatuur_c - 1.5


@pytest.mark.parametrize("koppeling", ["ac", "hybride"])
def test_zonnepanelen_in_de_load_balancing(koppeling):
    """Veel panelen op één fase: als ze meedoen, blijft de teruglevering onder de grens."""
    weer, prijzen = _nepdata()
    cfg = _cfg(koppeling=koppeling, topologie="3x1", capaciteit_kwh=3.0, omvormer_kw_per_fase=8.0)
    cfg.auto.aanwezig = False
    cfg.aansluiting.hoofdzekering_a = 16.0
    cfg.aansluiting.lb_batterij = False
    cfg.zon.velden[0].aantal_panelen = 20
    cfg.zon.velden[0].fase = 1
    niet_mee = voer_uit(cfg, weer, prijzen).kentallen
    cfg.aansluiting.lb_zonnepanelen = True
    mee = voer_uit(cfg, weer, prijzen).kentallen
    assert niet_mee["max_stroom_a"][0] > 16.0
    assert mee["max_stroom_a"][0] <= 16.0
    assert mee["afgeregeld_kwh"] > niet_mee["afgeregeld_kwh"]


def test_handelsplan_koopt_laag_en_verkoopt_hoog():
    """Het plan laadt in het goedkoopste uur en ontlaadt in het duurste."""
    koop = np.array([0.30, 0.05, 0.30, 0.60, 0.30])
    plan = plan_handel(
        energie_nu=0.0,
        energie_min=0.0,
        energie_max=10.0,
        laden_max_kw=10.0,
        ontladen_max_kw=10.0,
        rendement_enkel=0.95,
        slijtage_eur_per_kwh=0.02,
        netto_kwh=np.zeros(5),
        koop=koop,
        verkoop=koop - 0.02,
    )
    assert plan[1] < 0  # laden in het goedkoopste uur
    assert plan[3] > 0  # ontladen in het duurste uur


def test_handelsplan_doet_niets_bij_vlakke_prijs():
    """Zonder prijsverschil is er niets te verdienen en blijft de batterij stil.

    De batterij begint leeg: energie die er al in zit, verkoopt het plan wel,
    omdat ze aan het eind van de planperiode niets meer waard is.
    """
    plan = plan_handel(0.0, 0.0, 10.0, 5.0, 5.0, 0.95, 0.02, np.zeros(6), np.full(6, 0.25), np.full(6, 0.25))
    assert np.allclose(plan, 0.0)


def test_handelsplan_laad_en_ontlaadvermogen_apart():
    """Laden en ontladen hebben elk hun eigen grens (de twee C-snelheden)."""
    koop = np.array([0.05, 0.05, 0.05, 0.05, 0.60, 0.60])
    plan = plan_handel(0.0, 0.0, 10.0, 2.0, 8.0, 0.95, 0.0, np.zeros(6), koop, koop)
    assert plan.min() >= -2.0 - 1e-9  # laden met hooguit 2 kW
    assert plan.max() <= 8.0 + 1e-9  # ontladen met hooguit 8 kW
    assert plan.max() > 2.0  # en de ruimte boven 2 kW wordt ook gebruikt


def test_handelsplan_per_kwartier_en_binnen_de_aansluiting():
    """Het plan rekent ook per kwartier en blijft dan binnen de hoofdaansluiting."""
    koop = np.array([0.30, -0.20, 0.30, 0.90, 0.30, 0.30, 0.30, 0.30])
    # Het huis neemt zelf al 3 kW af; de aansluiting kan 5 kW aan.
    netto = np.full(8, 3.0 * 0.25)
    plan = plan_handel(
        0.0, 0.0, 10.0, 10.0, 10.0, 0.95, 0.0, netto, koop, koop, duur_h=0.25, net_max_kw=5.0, niveaus=81
    )
    assert plan[1] < 0  # laden in het kwartier met de negatieve prijs
    assert plan[3] > 0  # ontladen in het dure kwartier
    # Laden mag de afname niet boven 5 kW brengen: hooguit 2 kW laden.
    assert plan.min() >= -2.0 - 1e-9
    # Ontladen mag de teruglevering niet boven 5 kW brengen: hooguit 8 kW.
    assert plan.max() <= 8.0 + 1e-9


def _nep_onbalans(prijzen: pd.DataFrame) -> pd.DataFrame:
    """Maakt kwartierprijzen bij ``_nepdata``: elk uur een goedkoop en een duur kwartier."""
    kwartieren = pd.date_range(prijzen.index[0], periods=len(prijzen) * 4, freq="15min", tz="UTC")
    # Kwartier 0 van elk uur is spotgoedkoop, kwartier 2 peperduur.
    patroon = np.tile([-0.10, 0.08, 0.60, 0.08], len(prijzen))
    return pd.DataFrame({"afnemen_eur_kwh": patroon, "invoeden_eur_kwh": patroon}, index=kwartieren)


@pytest.mark.parametrize("tijdstap_min", [5, 15, 60])
def test_onbalans_handel(tijdstap_min):
    """Handel op de onbalansmarkt verdient aan de kwartierprijzen en respecteert de aansluiting.

    Bij een stap van 60 minuten zijn de kwartierprijzen tot één uurprijs
    gemiddeld en valt er in dit patroon niets te verdienen; de simulatie moet
    dan wel gewoon draaien.
    """
    weer, prijzen = _nepdata(dagen=4)
    onbalans = _nep_onbalans(prijzen)
    cfg = _cfg(strategie="onbalans", slijtage_eur_per_kwh=0.0, max_laad_c_rate=1.0, max_ontlaad_c_rate=1.0)
    cfg.algemeen.tijdstap_min = tijdstap_min
    cfg.auto.aanwezig = False
    cfg.tarieven.salderen = True
    cfg.aansluiting.hoofdzekering_a = 16.0
    uit = voer_uit(cfg, weer, prijzen, onbalans)
    r = uit.reeksen

    # De laadtoestand blijft binnen de grenzen en de zekering wordt niet
    # overschreden, ook al zou de handel liever harder gaan.
    assert r["soc"].min() >= cfg.batterij.min_soc_pct - 1e-6
    assert r["soc"].max() <= cfg.batterij.max_soc_pct + 1e-6
    assert max(uit.kentallen["max_stroom_a"]) <= 16.0 + 1e-6

    if tijdstap_min <= 15:
        # De handel levert geld op: er is een positief handelsresultaat, en
        # de kosten liggen lager dan zonder batterij.
        zonder = voer_uit(zonder_batterij(cfg), weer, prijzen).kentallen
        assert uit.kentallen["handelsresultaat_eur"] > 0
        assert uit.kentallen["kosten_eur"] < zonder["kosten_eur"]
        assert uit.kentallen["cycli"] > 1

        # De afrekening: de meter tegen de uurprijs, min het handelsresultaat.
        meter = np.where(r["net"] > 0, r["net"] * r["koop"], r["net"] * r["verkoop"]) * uit.profielen.basis.dt_h
        assert np.allclose(r["kosten"], meter - r["handel"])

        # Krijgt de klant een kleiner deel, dan levert het ook minder op.
        cfg.batterij.onbalans_klantdeel = 0.5
        minder = voer_uit(cfg, weer, prijzen, onbalans).kentallen
        assert minder["handelsresultaat_eur"] < uit.kentallen["handelsresultaat_eur"]
        assert minder["kosten_eur"] > uit.kentallen["kosten_eur"]


def test_onbalans_voorspelkwaliteit():
    """Een slechtere prijsvoorspelling levert minder op; de afrekening blijft op de werkelijke prijs.

    Waarom dit bestaat:
        Met de werkelijke prijzen in het plan is handel op de onbalansmarkt
        een bovengrens die niemand haalt. De voorspelkwaliteit moet die
        bovengrens omlaag brengen zonder de afrekening aan te raken.
    """
    weer, prijzen = _nepdata(dagen=4)
    onbalans = _nep_onbalans(prijzen)
    # De premie zelf: bij kwaliteit 1 onveranderd, bij 0 alleen het gemiddelde,
    # daartussen met precies de gevraagde samenhang met de werkelijkheid.
    werkelijk = np.random.default_rng(5).normal(0.0, 0.1, size=20000)
    volgorde = np.random.default_rng(6).permutation(len(werkelijk))
    assert voorspel_premie(werkelijk, 1.0, volgorde) is werkelijk
    assert np.allclose(voorspel_premie(werkelijk, 0.0, volgorde), werkelijk.mean())
    half = voorspel_premie(werkelijk, 0.5, volgorde)
    assert np.corrcoef(half, werkelijk)[0, 1] == pytest.approx(0.5, abs=0.03)

    kosten = {}
    for kwaliteit in (1.0, 0.5, 0.0):
        cfg = _cfg(strategie="onbalans", slijtage_eur_per_kwh=0.0, max_laad_c_rate=1.0, max_ontlaad_c_rate=1.0)
        cfg.algemeen.tijdstap_min = 15
        cfg.auto.aanwezig = False
        cfg.batterij.onbalans_voorspelkwaliteit = kwaliteit
        uit = voer_uit(cfg, weer, prijzen, onbalans)
        r = uit.reeksen
        kosten[kwaliteit] = uit.kentallen["kosten_eur"]
        # Ook met een voorspelling in het plan: de rekening is de meter min
        # het handelsresultaat tegen de werkelijke prijs.
        meter = np.where(r["net"] > 0, r["net"] * r["koop"], r["net"] * r["verkoop"]) * uit.profielen.basis.dt_h
        assert np.allclose(r["kosten"], meter - r["handel"])
    assert kosten[1.0] < kosten[0.5] < kosten[0.0]


def test_onbalans_vraagt_om_prijzen():
    """Zonder onbalansprijzen is de strategie niet te rekenen; zonder batterij zijn ze niet nodig."""
    weer, prijzen = _nepdata(dagen=2)
    cfg = _cfg(strategie="onbalans")
    with pytest.raises(ValueError):
        voer_uit(cfg, weer, prijzen)
    # De referentie zonder batterij rekent op het gewone contract af.
    voer_uit(zonder_batterij(cfg), weer, prijzen)


def test_kwartierprijzen_naar_tijdstap():
    """Elk kwartier houdt zijn prijs bij fijne stappen; grove stappen middelen."""
    kwartier = np.array([1.0, 2.0, 3.0, 4.0])
    assert kwartier_naar_tijdstap(kwartier, 15).tolist() == [1.0, 2.0, 3.0, 4.0]
    assert kwartier_naar_tijdstap(kwartier, 5).tolist() == [1.0] * 3 + [2.0] * 3 + [3.0] * 3 + [4.0] * 3
    assert kwartier_naar_tijdstap(kwartier, 30).tolist() == [1.5, 3.5]
    assert kwartier_naar_tijdstap(kwartier, 60).tolist() == [2.5]
    # 10 minuten deelt een kwartier niet: de middelste stap ligt half in elk.
    assert kwartier_naar_tijdstap(kwartier, 10).tolist() == pytest.approx([1.0, 1.5, 2.0, 3.0, 3.5, 4.0])


def test_onbalansbestand_inlezen(tmp_path, monkeypatch):
    """Een CSV in het formaat van TenneT komt op het UTC-kwartierraster van het jaar.

    Het formaat volgt de documentatie van TenneT (kolomnamen, lokale tijd,
    EUR/MWh). De wissel naar wintertijd is de lastige dag: die heeft 100
    kwartieren en de kloktijd is er dubbelzinnig.
    """
    import batsim.data as data

    monkeypatch.setattr(data, "DATA_MAP", tmp_path)
    lokaal = pd.date_range("2024-01-01", "2024-12-31 23:45", freq="15min", tz="Europe/Amsterdam")
    datum = lokaal.tz_localize(None).normalize()
    isp = pd.Series(1, index=range(len(lokaal))).groupby(datum).cumsum().to_numpy()
    prijs = np.arange(len(lokaal), dtype=float)
    bestand = tmp_path / "settlement.csv"
    pd.DataFrame(
        {
            "Timeinterval Start Loc": lokaal.strftime("%Y-%m-%dT%H:%M"),
            "Isp": isp,
            "Price Shortage": prijs,
            "Price Surplus": prijs - 10.0,
        }
    ).to_csv(bestand, index=False)

    tabel = importeer_onbalans(bestand, 2024)
    assert len(tabel) == 366 * 96
    assert str(tabel.index[0]) == "2024-01-01 00:00:00+00:00"
    # Lokaal 1 januari 00:00 is 31 december 23:00 UTC; UTC 00:00 is dus het
    # vijfde kwartier van het bestand. EUR/MWh wordt EUR/kWh.
    assert tabel["afnemen_eur_kwh"].iloc[0] == pytest.approx(4.0 / 1000.0)
    assert tabel["invoeden_eur_kwh"].iloc[0] == pytest.approx((4.0 - 10.0) / 1000.0)
    # Over de hele reeks, dus ook over beide klokwissels, loopt de prijs
    # gewoon door: elk kwartier staat op zijn eigen plek.
    stappen = np.diff(tabel["afnemen_eur_kwh"].to_numpy()[:-4]) * 1000.0
    assert np.allclose(stappen, 1.0)
    assert data.laad_onbalans(2024).shape == tabel.shape


@pytest.mark.parametrize("jaar", [2021, 2022, 2023, 2024, 2025])
def test_meegeleverde_onbalansprijzen(jaar, tmp_path, monkeypatch):
    """De meegeleverde bestanden van TenneT zijn voor elk jaar in te lezen.

    Elk kwartier van het jaar heeft een prijs, en de bedragen hebben de orde
    van grootte van euro's per kWh (dus niet per MWh, en niet met een
    verkeerd gelezen decimaalteken).
    """
    import batsim.data as data

    # De omgezette tabel gaat naar een tijdelijke map, niet naar ``data/``.
    monkeypatch.setattr(data, "DATA_MAP", tmp_path)
    assert data.onbalans_beschikbaar(jaar)
    tabel = data.laad_onbalans(jaar)
    assert len(tabel) == len(data.kwartieren_van_jaar(jaar))
    assert not tabel.isna().any().any()
    assert -0.5 < tabel["afnemen_eur_kwh"].mean() < 0.5
    assert tabel["afnemen_eur_kwh"].abs().max() < 10.0
    # Afnemen kost nooit minder dan invoeden oplevert (de dubbele prijs).
    assert (tabel["afnemen_eur_kwh"] >= tabel["invoeden_eur_kwh"] - 1e-9).mean() > 0.99


def test_offgrid_dagen():
    """Een dag telt als off-grid als er niets uit het net kwam; een grotere batterij geeft er meer."""
    from batsim.resultaat import offgrid_dagen

    # Vier dagen van 24 uur: geen afname, alleen teruglevering, een beetje
    # afname, en weer geen afname.
    dag_nr = np.repeat(np.arange(4), 24)
    net = np.zeros(96)
    net[24:48] = -2.0
    net[60] = 1.0
    assert offgrid_dagen(dag_nr, net, 1.0) == (3, 2)

    weer, prijzen = _nepdata()
    cfg = _cfg(strategie="eigen_verbruik", capaciteit_kwh=40.0, omvormer_kw_per_fase=5.0)
    cfg.auto.aanwezig = False
    groot = voer_uit(cfg, weer, prijzen).kentallen
    zonder = voer_uit(zonder_batterij(cfg), weer, prijzen).kentallen
    assert zonder["offgrid_dagen"] == 0
    assert groot["offgrid_dagen"] > 0
    assert groot["offgrid_langste_reeks"] <= groot["offgrid_dagen"]


def test_oud_bestand_met_een_c_snelheid():
    """Een bestand van voor de splitsing geeft zijn ene C-snelheid aan laden en ontladen."""
    oud = Config().naar_dict()
    del oud["batterij"]["max_laad_c_rate"]
    del oud["batterij"]["max_ontlaad_c_rate"]
    oud["batterij"]["max_c_rate"] = 1.0
    cfg = Config.uit_dict(oud)
    assert cfg.batterij.max_laad_c_rate == 1.0
    assert cfg.batterij.max_ontlaad_c_rate == 1.0


def test_ontlaadsnelheid_begrenst_het_ontladen():
    """Met een lage ontlaadsnelheid levert de batterij minder vermogen dan ze laadt."""
    weer, prijzen = _nepdata()
    cfg = _cfg(strategie="eigen_verbruik", max_laad_c_rate=1.0, max_ontlaad_c_rate=0.1)
    r = voer_uit(cfg, weer, prijzen).reeksen
    # ``batterij`` is het vermogen aan de DC-kant: positief = ontladen.
    assert r["batterij"].max() <= 0.1 * cfg.batterij.capaciteit_kwh + 1e-6
    assert -r["batterij"].min() > 0.1 * cfg.batterij.capaciteit_kwh


def test_zonder_zonnepanelen_is_er_geen_zon():
    """Met de schakelaar uit leveren de panelen niets, in beide architecturen."""
    weer, prijzen = _nepdata()
    for koppeling in ("ac", "hybride"):
        cfg = _cfg(koppeling=koppeling)
        cfg.zon.aanwezig = False
        k = voer_uit(cfg, weer, prijzen).kentallen
        assert k["zon_kwh"] == 0
        assert k["kwp"] == 0
        assert k["investering"]["panelen"] == 0


def _congestie_cfg(**batterij) -> Config:
    """Geeft een instelling met stevige netcongestie en zonder auto (die leidt af)."""
    cfg = _cfg(**batterij)
    cfg.netcongestie.actief = True
    cfg.netcongestie.dagvariatie_v = 0.0
    cfg.auto.aanwezig = False
    return cfg


def test_netcongestie_schakelt_panelen_uit():
    """Bij overspanning valt een deel van de zonneproductie weg; zonder congestie niets."""
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg()
    met = voer_uit(zonder_batterij(cfg), weer, prijzen)
    assert met.kentallen["uren_overspanning_straat"] > 0
    assert met.kentallen["uitgeschakeld_kwh"] > 0
    # Ligt de straat ruim boven de grens, dan kan geen enkele fase leveren:
    # het eigen verbruik trekt de spanning hooguit een paar tienden omlaag.
    r = met.reeksen
    ruim_boven = r["spanning_straat"] > cfg.zon.uitschakelspanning_v + 2.0
    assert ruim_boven.any()
    assert r.loc[ruim_boven, "zon"].max() == 0

    cfg.netcongestie.actief = False
    zonder = voer_uit(zonder_batterij(cfg), weer, prijzen)
    assert zonder.kentallen["uitgeschakeld_kwh"] == 0
    assert zonder.kentallen["zon_kwh"] > met.kentallen["zon_kwh"]


def test_terugregelen_verliest_minder_dan_uitschakelen():
    """Een terugregelende omvormer verliest alleen het teveel, en blijft daarbij op de grens.

    De netimpedantie is hier hoog gekozen, zodat de eigen teruglevering de
    spanning ruim over de grens tilt: dat is het geval waarin uitschakelen de
    hele productie kost en terugregelen maar een deel.
    """
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg()
    cfg.netcongestie.netimpedantie_ohm = 0.6
    grens = cfg.zon.uitschakelspanning_v
    uit = voer_uit(zonder_batterij(cfg), weer, prijzen)
    cfg.zon.bij_overspanning = "terugregelen"
    regel = voer_uit(zonder_batterij(cfg), weer, prijzen)

    assert 0 < regel.kentallen["uitgeschakeld_kwh"] < uit.kentallen["uitgeschakeld_kwh"]
    assert regel.kentallen["zon_kwh"] > uit.kentallen["zon_kwh"]
    # Wat er niet geleverd is, staat als verlies geboekt: benut plus verloren
    # is in beide gevallen de volle productie.
    dt = uit.profielen.basis.dt_h
    for uitkomst in (uit, regel):
        r = uitkomst.reeksen
        vol = (uitkomst.profielen.pv_ac.sum() + uitkomst.profielen.pv_dc.sum()) * dt
        assert (r["zon"] + r["uitgeschakeld"] + r["afgeregeld"]).sum() * dt == pytest.approx(vol)
    # Geen fase levert terug boven de grens.
    r = regel.reeksen
    for fase in (1, 2, 3):
        levert_terug = r[f"net_l{fase}"] < -1e-6
        assert r.loc[levert_terug, f"spanning_l{fase}"].max() <= grens + 0.01
    # Ligt de straat zelf boven de grens, dan levert geen fase terug. De
    # panelen mogen dan nog wel een deel van het eigen verbruik dekken: wat
    # het huis afneemt trekt de spanning omlaag, en tot de grens is er ruimte.
    boven = r["spanning_straat"] > grens
    assert boven.any()
    assert r.loc[boven, ["net_l1", "net_l2", "net_l3"]].to_numpy().min() >= -1e-6


@pytest.mark.parametrize("koppeling", ["ac", "hybride"])
def test_terugregelen_met_batterij_laadt_niet_uit_het_net(koppeling):
    """Bij eigen verbruik blijft de batterij op zonne-overschot laden, ook als de panelen teruggeregeld worden."""
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(koppeling=koppeling)
    cfg.netcongestie.netimpedantie_ohm = 0.6
    cfg.zon.bij_overspanning = "terugregelen"
    uit = voer_uit(cfg, weer, prijzen)
    r = uit.reeksen
    assert uit.kentallen["uitgeschakeld_kwh"] > 0
    laadt = r["batterij"] < -0.05
    if koppeling == "ac":
        # Laden (negatief batterijvermogen) terwijl het huis van het net
        # afneemt, zou betekenen dat de accu uit het net laadt.
        assert r.loc[laadt, "net"].max() < 0.05
    else:
        # Hybride: bij overspanning in de straat begrenst de omvormer wat hij
        # aan de AC-kant levert. Het huis neemt dan van het net af terwijl de
        # zon aan de DC-kant de accu in gaat; dat is geen laden uit het net.
        # De accu laadt dus nooit met meer dan de panelen op dat moment geven.
        zon_dc = uit.profielen.pv_dc.sum(axis=1)
        assert (-r["batterij"] - zon_dc)[laadt].max() < 0.05


def test_spanningssteun_redt_zonneproductie():
    """Aparte omvormers: met spanningssteun gaat er minder zon verloren dan zonder."""
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(koppeling="ac", capaciteit_kwh=40.0, omvormer_kw_per_fase=5.0)
    zonder_steun = voer_uit(cfg, weer, prijzen).kentallen
    cfg.batterij.spanningssteun = True
    met_steun = voer_uit(cfg, weer, prijzen).kentallen
    assert met_steun["uitgeschakeld_kwh"] < zonder_steun["uitgeschakeld_kwh"]
    assert met_steun["zon_kwh"] > zonder_steun["zon_kwh"]


@pytest.mark.parametrize("koppeling", ["ac", "hybride"])
@pytest.mark.parametrize("gedrag", ["uitschakelen", "terugregelen"])
def test_ruimte_bewaren_redt_zon_die_anders_verloren_ging(koppeling, gedrag):
    """Met ruimte bewaren is de accu niet al vol als de overspanning begint.

    Een kleine accu en een hoge netimpedantie: zonder bewaren is de accu vol
    voor het middaguur en gaat het teveel verloren. Met bewaren levert de
    batterij de ochtendstroom terug en laadt ze wat anders verloren ging.
    """
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(koppeling=koppeling, capaciteit_kwh=8.0, spanningssteun=True)
    cfg.netcongestie.netimpedantie_ohm = 0.6
    cfg.zon.bij_overspanning = gedrag
    zonder = voer_uit(cfg, weer, prijzen).kentallen
    cfg.batterij.ruimte_bewaren = True
    met = voer_uit(cfg, weer, prijzen).kentallen
    assert met["uitgeschakeld_kwh"] < zonder["uitgeschakeld_kwh"]
    assert met["zon_kwh"] > zonder["zon_kwh"]
    # De gewonnen zon gaat het net op.
    assert met["teruglevering_kwh"] > zonder["teruglevering_kwh"]
    if koppeling == "hybride":
        # Het bewaren kost geen eigen verbruik van betekenis. Alleen bij
        # hybride te toetsen: bij aparte omvormers trekt de steun bewust
        # netstroom om de panelen aan te houden (stap 2b van de tijdlus), en
        # met bewaarde ruimte kan ze dat vaker.
        assert met["afname_kwh"] < zonder["afname_kwh"] * 1.05 + 1.0


def test_ruimte_bewaren_doet_niets_zonder_steun_of_congestie():
    """De schakelaar is een uitbreiding van de steun: zonder steun of zonder netcongestie verandert er niets."""
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(capaciteit_kwh=8.0, spanningssteun=False)
    zonder = voer_uit(cfg, weer, prijzen).kentallen
    cfg.batterij.ruimte_bewaren = True
    assert voer_uit(cfg, weer, prijzen).kentallen["kosten_eur"] == zonder["kosten_eur"]

    cfg.batterij.spanningssteun = True
    cfg.batterij.ruimte_bewaren = False
    cfg.netcongestie.actief = False
    zonder = voer_uit(cfg, weer, prijzen).kentallen
    cfg.batterij.ruimte_bewaren = True
    assert voer_uit(cfg, weer, prijzen).kentallen["kosten_eur"] == zonder["kosten_eur"]


def test_hybride_redt_zon_ook_zonder_steun():
    """Hybride benut bij overspanning nog zon, en steun maakt het niet slechter.

    Een afgeschakelde hybride omvormer laadt de accu nog met zonnestroom aan de
    DC-kant; een afgeschakelde PV-omvormer levert niets meer. Ligt de straat
    ruim boven de grens, dan is er bij aparte omvormers dus geen zon (zie
    ``test_netcongestie_schakelt_panelen_uit``) en bij hybride wel.
    """
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(koppeling="hybride")
    uit = voer_uit(cfg, weer, prijzen)
    hybride = uit.kentallen
    r = uit.reeksen
    ruim_boven = r["spanning_straat"] > cfg.zon.uitschakelspanning_v + 2.0
    assert r.loc[ruim_boven, "zon"].max() > 0
    # Die zon gaat de accu in, niet het net op.
    assert r.loc[ruim_boven, "net"].min() >= -1e-9
    cfg.batterij.spanningssteun = True
    met_steun = voer_uit(cfg, weer, prijzen).kentallen
    assert met_steun["uitgeschakeld_kwh"] <= hybride["uitgeschakeld_kwh"] + 1e-6


@pytest.mark.parametrize("koppeling", ["ac", "hybride"])
def test_energiebalans_met_netcongestie(koppeling):
    """Ook met uitgeschakelde panelen en spanningssteun verdwijnt er geen energie."""
    weer, prijzen = _nepdata()
    cfg = _congestie_cfg(koppeling=koppeling, spanningssteun=True)
    uit = voer_uit(cfg, weer, prijzen)
    r = uit.reeksen
    dt = uit.profielen.basis.dt_h
    erin = (r["zon"].sum() + r["net"].sum()) * dt
    verbruik = (r["huishouden"] + r["warmtepomp"] + r["auto"]).sum() * dt
    accu_erbij = (r["soc"].iloc[-1] - cfg.batterij.start_soc_pct) / 100.0 * cfg.batterij.capaciteit_kwh
    verlies = erin - verbruik - accu_erbij
    assert 0 < verlies < 0.25 * (r["zon"].sum() * dt + verbruik)


def test_investering_per_onderdeel():
    """Apart: PV- en batterij-omvormers. Hybride: alleen hybride omvormers."""
    apart = investering(_cfg(koppeling="ac"))
    assert apart["pv_omvormers"] > 0 and apart["batterij_omvormers"] > 0 and apart["hybride_omvormers"] == 0
    hybride = investering(_cfg(koppeling="hybride"))
    assert hybride["pv_omvormers"] == 0 and hybride["batterij_omvormers"] == 0 and hybride["hybride_omvormers"] > 0
    for posten in (apart, hybride):
        assert posten["totaal"] == pytest.approx(sum(v for k, v in posten.items() if k != "totaal"))
    # Zonder batterij blijven alleen de panelen en hun omvormer over.
    kaal = investering(zonder_batterij(_cfg(koppeling="hybride")))
    assert kaal["batterijen"] == 0 and kaal["hybride_omvormers"] == 0 and kaal["pv_omvormers"] > 0


def test_wat_in_bezit_is_kost_niets():
    """Bestaande panelen, batterij en omvormers blijven buiten de investering; uitbreiding niet."""
    cfg = _cfg(koppeling="ac", capaciteit_kwh=15.0)
    alles_nieuw = investering(cfg)

    # Alle 12 panelen liggen er al: geen panelen en geen PV-omvormer.
    cfg.zon.velden[0].panelen_in_bezit = 12
    assert investering(cfg)["panelen"] == 0
    assert investering(cfg)["pv_omvormers"] == 0

    # Vier panelen erbij op hetzelfde veld: alleen die vier tellen.
    cfg.zon.velden[0].aantal_panelen = 16
    assert investering(cfg)["panelen"] == pytest.approx(alles_nieuw["panelen"] * 4 / 12)
    assert investering(cfg)["pv_omvormers"] == pytest.approx(alles_nieuw["pv_omvormers"] * 4 / 12)

    # 5 van de 15 kWh staat er al: 10 kWh kopen, zonder vaste kosten.
    cfg.batterij.in_bezit_kwh = 5.0
    assert investering(cfg)["batterijen"] == pytest.approx(10.0 * cfg.investering.batterij_eur_per_kwh)
    # Meer in bezit dan ingesteld levert geen geld op.
    cfg.batterij.in_bezit_kwh = 40.0
    assert investering(cfg)["batterijen"] == 0

    # De omvormers bij de batterij, apart en hybride.
    cfg.batterij.omvormers_in_bezit = True
    assert investering(cfg)["batterij_omvormers"] == 0
    cfg.batterij.koppeling = "hybride"
    assert investering(cfg)["hybride_omvormers"] == 0

    # De simulatie zelf verandert er niet door: het gaat alleen om geld.
    assert len(in_bezit(cfg)) == 3


def test_tapwater_schakelaar():
    """Zonder tapwater via de warmtepomp is er geen tapwaterwarmte en minder verbruik."""
    weer, prijzen = _nepdata(zomer=False)
    cfg = _cfg()
    met = voer_uit(cfg, weer, prijzen).kentallen
    cfg.warmtepomp.tapwater_via_warmtepomp = False
    zonder = voer_uit(cfg, weer, prijzen).kentallen
    assert met["tapwater_kwh"] > 0
    assert zonder["tapwater_kwh"] == 0
    assert zonder["warmtepomp_kwh"] < met["warmtepomp_kwh"]


def test_wtw_telt_alleen_als_hij_er_is():
    """Het WTW-rendement doet niets zolang er geen WTW-unit is."""
    cfg = Config()
    cfg.huis.wtw_aanwezig = False
    cfg.huis.wtw_rendement = 0.8
    zonder = warmteverlies_w_per_k(cfg.huis)
    cfg.huis.wtw_aanwezig = True
    assert warmteverlies_w_per_k(cfg.huis) < zonder


def test_config_heen_en_terug():
    """Een bewaarde instelling komt ongewijzigd terug."""
    cfg = Config()
    cfg.batterij.capaciteit_kwh = 22.5
    cfg.zon.velden[0].naam = "Schuur"
    assert Config.uit_dict(cfg.naar_dict()).naar_dict() == cfg.naar_dict()


def test_jaarverbruik_basislast_en_apparaat():
    """De kWh per jaar die de app bij het invullen toont, kloppen met de rekensom."""
    hh = Huishouden(basislast_w=[100.0, 50.0, 0.0], apparaten=[])
    # 150 W, 8760 uur.
    assert basislast_kwh_per_jaar(hh) == pytest.approx(1314.0)
    # 2 kW, een halfuur, elke dag: 1 kWh per dag.
    assert apparaat_kwh_per_jaar(Apparaat("Test", 2000, 30, 7, 8, 20, 1)) == pytest.approx(365.0)
    # Een rij die de simulatie overslaat, telt ook hier niet mee.
    assert apparaat_kwh_per_jaar(Apparaat("Uit", 2000, 30, 0, 8, 20, 1)) == 0.0


def test_jaarverbruik_past_bij_het_gesimuleerde_profiel():
    """Het getal in de app en het profiel van de simulatie vertellen hetzelfde.

    Het getal is een verwachting en het profiel een trekking met toeval, dus
    gelijk zijn ze niet; over een heel jaar blijft het verschil wel klein.
    Loopt dit uiteen, dan is een van de twee berekeningen gewijzigd zonder de
    andere.

    Bewust niet met de standaardapparaten: daar zitten apparaten bij die lang
    draaien en in een smal tijdvak starten (verlichting: vier uur, start
    tussen 18 en 19 uur). Twee beurten op één dag vallen dan samen, de
    simulatie telt die overlap één keer en komt zo'n 8% onder de som van de
    rijen uit. Dat is gedrag van het model, geen rekenfout; dit apparaat is
    kort en breed gespreid, zodat overlap hier geen rol speelt.
    """
    hh = Huishouden(basislast_w=[60.0, 50.0, 40.0], apparaten=[Apparaat("Kort", 2000, 3, 35, 0, 24, 1)])
    dt_h = 5 / 60
    per_dag = int(24 / dt_h)
    dag_nr = np.repeat(np.arange(365), per_dag)
    lokaal_uur = np.tile(np.arange(per_dag) * dt_h, 365)
    profiel = huishoud_profiel(hh, dag_nr, lokaal_uur, dt_h, np.random.default_rng(1))

    gesimuleerd = profiel.sum() * dt_h
    verwacht = basislast_kwh_per_jaar(hh) + sum(apparaat_kwh_per_jaar(a) for a in hh.apparaten)
    assert gesimuleerd == pytest.approx(verwacht, rel=0.05)
