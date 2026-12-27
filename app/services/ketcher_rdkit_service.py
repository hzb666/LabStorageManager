"""RDKit-backed structure conversion and utility helpers for Ketcher."""
from __future__ import annotations

from collections import defaultdict
from functools import reduce
from typing import Any

from rdkit import Chem
from rdkit.Chem import Descriptors, rdDepictor, rdMolDescriptors

try:
    from rdkit.Chem import inchi
except Exception:  # noqa: BLE001 - optional RDKit component.
    inchi = None

from app.services.rdkit_smiles import mol_from_smiles_quiet_h_removal

MIME_MOL = "chemical/x-mdl-molfile"
MIME_KET = "chemical/x-indigo-ket"
MIME_SMILES = "chemical/x-daylight-smiles"
MIME_CXSMILES = "chemical/x-chemaxon-cxsmiles"
MIME_SMARTS = "chemical/x-daylight-smarts"
MIME_INCHI = "chemical/x-inchi"
MIME_INCHI_AUX = "chemical/x-inchi-aux"
MIME_INCHI_KEY = "chemical/x-inchi-key"
MIME_CDXML = "chemical/x-cdxml"
MIME_SDF = "chemical/x-sdf"

_MOL_INPUT_MIMES = frozenset({MIME_MOL, MIME_SDF})
_INCHI_INPUT_MIMES = frozenset({MIME_INCHI, MIME_INCHI_AUX})
_SMILES_OUTPUT_MIMES = frozenset({MIME_SMILES, MIME_CXSMILES})
_EMPTY_PROPERTIES: dict[str, str | float] = {
    "gross": "",
    "molecular-weight": 0.0,
    "monoisotopic-mass": 0.0,
    "most-abundant-mass": 0.0,
    "mass-composition": "",
}


def _combine_mols(mols: list[Any] | None):
    valid = [mol for mol in (mols or []) if mol is not None and mol.GetNumAtoms() > 0]
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]
    return reduce(Chem.CombineMols, valid)


def _parse_cdxml(raw: str):
    if not hasattr(Chem, "MolsFromCDXML"):
        raise ValueError("当前 RDKit 版本不支持 CDXML 解析")
    try:
        mols = Chem.MolsFromCDXML(raw, sanitize=True, removeHs=False)
    except (ValueError, RuntimeError):
        mols = None
    combined = _combine_mols(mols)
    if combined is not None:
        return combined
    try:
        mols = Chem.MolsFromCDXML(raw, sanitize=False, removeHs=False)
    except (ValueError, RuntimeError):
        return None
    combined = _combine_mols(mols)
    if combined is not None:
        try:
            combined.UpdatePropertyCache(strict=False)
        except (ValueError, RuntimeError):
            pass
    return combined


def _parse_molblock(raw: str):
    first_record = raw.split("$$$$", 1)[0]
    try:
        mol = Chem.MolFromMolBlock(first_record, sanitize=True, removeHs=False)
    except (ValueError, RuntimeError):
        mol = None
    if mol is not None:
        return mol
    try:
        mol = Chem.MolFromMolBlock(first_record, sanitize=False, removeHs=False)
    except (ValueError, RuntimeError):
        return None
    if mol is not None:
        try:
            mol.UpdatePropertyCache(strict=False)
        except (ValueError, RuntimeError):
            pass
    return mol


def _parse_smiles(raw: str):
    clean = raw.split(" |", 1)[0].strip() if " |" in raw else raw.strip()
    if not clean:
        return None
    mol = mol_from_smiles_quiet_h_removal(clean)
    if mol is not None:
        return mol
    try:
        mol = Chem.MolFromSmiles(clean, sanitize=False)
    except (ValueError, RuntimeError):
        mol = None
    if mol is not None:
        try:
            mol.UpdatePropertyCache(strict=False)
        except (ValueError, RuntimeError):
            pass
        return mol
    try:
        return Chem.MolFromSmarts(clean)
    except (ValueError, RuntimeError):
        return None


def _extract_inchi_line(raw: str) -> str:
    return next(
        (line.strip() for line in raw.splitlines() if line.lstrip().startswith("InChI=")),
        raw.strip(),
    )


def _parse_input_mol(struct: str, input_format: str | None = None):
    if not struct or not struct.strip():
        return None
    try:
        if input_format == MIME_CDXML or "<cdxml" in struct.lower():
            mol = _parse_cdxml(struct)
        elif input_format in _MOL_INPUT_MIMES or "M  END" in struct:
            mol = _parse_molblock(struct)
        elif input_format in _INCHI_INPUT_MIMES or struct.lstrip().startswith("InChI="):
            mol = Chem.MolFromInchi(_extract_inchi_line(struct))
        elif input_format == MIME_SMARTS:
            mol = Chem.MolFromSmarts(struct.strip())
        else:
            mol = _parse_smiles(struct.strip())
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"无法解析该分子结构: {exc}") from exc
    if mol is None:
        raise ValueError("无法解析该分子结构")
    return mol


def _has_non_wildcard_query_features(mol) -> bool:
    if any(bond.HasQuery() for bond in mol.GetBonds()):
        return True
    for atom in mol.GetAtoms():
        if not atom.HasQuery():
            continue
        if atom.GetAtomicNum() != 0 or atom.DescribeQuery().strip() != "AtomNull":
            return True
    return False


def _ensure_2d_coords(mol, *, force: bool = False) -> None:
    if force or mol.GetNumConformers() == 0:
        rdDepictor.Compute2DCoords(mol)


def _mol_to_molblock(mol, *, v3000: bool = False, kekulize: bool = True) -> str:
    _ensure_2d_coords(mol, force=False)
    try:
        if v3000:
            try:
                return Chem.MolToV3KMolBlock(mol, kekulize=kekulize)
            except Chem.KekulizeException:
                return Chem.MolToV3KMolBlock(mol, kekulize=False)
        try:
            return Chem.MolToMolBlock(mol, kekulize=kekulize)
        except Chem.KekulizeException:
            return Chem.MolToMolBlock(mol, kekulize=False)
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"无法导出分子结构: {exc}") from exc


def _require_inchi():
    if inchi is None:
        raise ValueError("当前 RDKit 环境未启用 InChI 支持")
    return inchi


def convert_structure(
    struct: str,
    *,
    output_format: str,
    input_format: str | None = None,
    options: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Convert a molecule between Ketcher-compatible chemical formats using RDKit."""
    if not struct or not struct.strip():
        return ("", output_format)
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ("", output_format)

    try:
        if output_format in _SMILES_OUTPUT_MIMES:
            if _has_non_wildcard_query_features(mol):
                raise ValueError("Query features cannot be serialized to SMILES")
            if output_format == MIME_CXSMILES:
                return (Chem.MolToCXSmiles(mol, canonical=True, isomericSmiles=True), output_format)
            return (Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True), output_format)

        if output_format == MIME_SMARTS:
            return (Chem.MolToSmarts(mol), output_format)

        if output_format == MIME_INCHI:
            return (_require_inchi().MolToInchi(mol) or "", output_format)

        if output_format == MIME_INCHI_AUX:
            inchi_str, aux_str = _require_inchi().MolToInchiAndAuxInfo(mol)
            return (f"{inchi_str}\n{aux_str}".strip() if inchi_str else "", output_format)

        if output_format == MIME_INCHI_KEY:
            return (_require_inchi().MolToInchiKey(mol) or "", output_format)

        if output_format in (MIME_MOL, MIME_KET, MIME_SDF):
            v3000 = (
                str((options or {}).get("molfile-saving-mode", "")).strip() == "3000"
                and output_format != MIME_KET
            )
            molblock = _mol_to_molblock(mol, v3000=v3000, kekulize=True)
            if output_format == MIME_SDF:
                return (f"{molblock.rstrip()}\n$$$$\n", MIME_SDF)
            return (molblock, MIME_MOL)
    except ValueError:
        raise
    except RuntimeError as exc:
        raise ValueError(f"结构转换失败: {exc}") from exc

    raise ValueError(f"Unsupported output format: {output_format}")


def layout_structure(struct: str, *, input_format: str | None = None) -> str:
    """Recompute clean 2D coordinates and return a V2000 MolBlock."""
    if not struct or not struct.strip():
        return ""
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ""
    _ensure_2d_coords(mol, force=True)
    return _mol_to_molblock(mol, kekulize=True)


def aromatize_structure(struct: str, *, input_format: str | None = None) -> str:
    """Set aromaticity flags on a structure and return a V2000 MolBlock."""
    if not struct or not struct.strip():
        return ""
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ""
    _ensure_2d_coords(mol, force=False)
    try:
        Chem.SetAromaticity(mol)
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"芳香化失败: {exc}") from exc
    return _mol_to_molblock(mol, kekulize=False)


def dearomatize_structure(struct: str, *, input_format: str | None = None) -> str:
    """Kekulize an aromatic structure and return a V2000 MolBlock."""
    if not struct or not struct.strip():
        return ""
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ""
    _ensure_2d_coords(mol, force=False)
    try:
        Chem.Kekulize(mol, clearAromaticFlags=True)
    except (ValueError, RuntimeError, Chem.KekulizeException) as exc:
        raise ValueError(f"去芳香化失败: {exc}") from exc
    return _mol_to_molblock(mol, kekulize=True)


def toggle_explicit_hydrogens(
    struct: str,
    *,
    mode: str = "auto",
    input_format: str | None = None,
) -> str:
    """Add or remove explicit hydrogens and return a V2000 MolBlock."""
    if not struct or not struct.strip():
        return ""
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ""
    try:
        folded = Chem.RemoveHs(mol)
        has_removable_h = folded.GetNumAtoms() < mol.GetNumAtoms()
        if mode == "fold" or (mode == "auto" and has_removable_h):
            mol = folded
        else:
            mol = Chem.AddHs(mol)
            _ensure_2d_coords(mol, force=True)
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"显式氢切换失败: {exc}") from exc
    return _mol_to_molblock(mol, kekulize=True)


def _format_mass_composition(mol) -> str:
    mol_with_h = Chem.AddHs(mol)
    mass_by_symbol: dict[str, float] = defaultdict(float)
    total_mass = 0.0
    for atom in mol_with_h.GetAtoms():
        if atom.GetAtomicNum() == 0:
            continue
        atom_mass = float(atom.GetMass())
        mass_by_symbol[atom.GetSymbol()] += atom_mass
        total_mass += atom_mass
    if total_mass <= 0:
        return ""
    return " ".join(
        f"{symbol} {round((mass_by_symbol[symbol] / total_mass) * 100.0, 2)}"
        for symbol in sorted(mass_by_symbol)
    )


def calculate_properties(struct: str, *, input_format: str | None = None) -> dict[str, str | float]:
    """Compute molecular formula, weights, and elemental mass composition."""
    if not struct or not struct.strip():
        return dict(_EMPTY_PROPERTIES)
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return dict(_EMPTY_PROPERTIES)
    try:
        exact_mass = round(float(Descriptors.ExactMolWt(mol)), 6)
        return {
            "gross": rdMolDescriptors.CalcMolFormula(mol),
            "molecular-weight": round(float(Descriptors.MolWt(mol)), 4),
            "monoisotopic-mass": exact_mass,
            "most-abundant-mass": exact_mass,
            "mass-composition": _format_mass_composition(mol),
        }
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"属性计算失败: {exc}") from exc


def check_structure(struct: str, *, input_format: str | None = None) -> dict[str, str]:
    """Run RDKit chemistry problem detection on a structure."""
    if not struct or not struct.strip():
        return {}
    try:
        if input_format in _MOL_INPUT_MIMES or "M  END" in struct:
            mol = Chem.MolFromMolBlock(struct.split("$$$$", 1)[0], sanitize=False, removeHs=False)
        else:
            mol = _parse_input_mol(struct, input_format)
        if mol is None:
            return {"valence": "无法解析该分子结构"}
        if not hasattr(Chem, "DetectChemistryProblems"):
            return {}
        problems = Chem.DetectChemistryProblems(mol)
    except (ValueError, RuntimeError):
        return {"valence": "无法解析该分子结构"}
    if not problems:
        return {}
    return {"valence": "; ".join(problem.Message() for problem in problems)}


def get_inchikey(struct: str, *, input_format: str | None = None) -> str:
    """Compute InChIKey for a structure."""
    if not struct or not struct.strip():
        return ""
    mol = _parse_input_mol(struct, input_format)
    if mol is None or mol.GetNumAtoms() == 0:
        return ""
    try:
        return _require_inchi().MolToInchiKey(mol) or ""
    except ValueError:
        raise
    except RuntimeError as exc:
        raise ValueError(f"InChIKey 计算失败: {exc}") from exc
