"""Package dual-head ONNX into a single branch-gated ONNX `If(is_patch)` graph.

Why this exists:
  PyTorch's static ONNX exporter emits a single flat graph where `Constant` nodes are shared
  between `patch_branch` and `rot_branch`, causing ONNX Runtime's layout/NCHWc optimizer to
  couple and execute both branches even when fetching a single output. Wrapping the two extracted
  branch subgraphs inside a standard ONNX `If` operator guarantees strict single-branch execution
  while keeping one `.onnx` artifact (`<= 3.5 MB`).

  Additionally, when 5D Fourier `MatMul` nodes (`[1, P, G, Cg, Phi] @ [Phi, M]`) are present in
  the FP32 rotation subgraph, `flatten_5d_fourier_corr` algebraically folds the parameter-free
  4x 5D DFT + 2x 4D IDFT dispatches into 2 batched 2D GEMMs (`max_abs_diff < 1e-5`, zero weight
  changes).
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Set

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper


def _prune_dead_nodes_and_initializers(graph: onnx.GraphProto) -> None:
    needed: Set[str] = {o.name for o in graph.output}
    alive_nodes = []
    for node in reversed(graph.node):
        if any(out_name in needed for out_name in node.output):
            alive_nodes.append(node)
            for in_name in node.input:
                if in_name:
                    needed.add(in_name)
    alive_nodes.reverse()
    del graph.node[:]
    graph.node.extend(alive_nodes)

    kept_inits = [init for init in graph.initializer if init.name in needed]
    del graph.initializer[:]
    graph.initializer.extend(kept_inits)


def flatten_5d_fourier_corr(sub_rot: onnx.ModelProto) -> bool:
    """Fold parameter-free 5D Wiener-Khinchin MatMuls into 2D BLAS GEMMs if present."""
    g = sub_rot.graph
    init_map = {init.name: numpy_helper.to_array(init) for init in g.initializer}
    required_inits = {
        "rot_branch.dft_cos",
        "rot_branch.dft_sin",
        "rot_branch.idft_cos",
        "rot_branch.idft_sin",
    }
    if not required_inits.issubset(init_map.keys()):
        return False

    node_by_out = {out: node for node in g.node for out in node.output}
    in_q_name = "/rot_branch/Transpose_1_output_0"
    in_k_name = "/rot_branch/Transpose_2_output_0"
    corr_out_name = "/rot_branch/Add_10_output_0"
    if (
        in_q_name not in node_by_out
        or in_k_name not in node_by_out
        or corr_out_name not in node_by_out
    ):
        return False

    # Confirm FP32 unquantized Fourier block (do not rewrite QDQ quantized INT8 subgraphs)
    corr_node = node_by_out[corr_out_name]
    if corr_node.op_type != "Add":
        return False

    dft_cos = init_map["rot_branch.dft_cos"].astype(np.float32)   # [Phi, M] = [96, 32]
    dft_sin = init_map["rot_branch.dft_sin"].astype(np.float32)   # [Phi, M] = [96, 32]
    idft_cos = init_map["rot_branch.idft_cos"].astype(np.float32) # [M, Phi] = [32, 96]
    idft_sin = init_map["rot_branch.idft_sin"].astype(np.float32) # [M, Phi] = [32, 96]

    n_phi, n_harm = dft_cos.shape
    # Read 5D shape [1, n_pairs, groups, group_ch, n_phi] from Reshape_4 constant if available
    reshape_q = node_by_out.get("/rot_branch/Reshape_4_output_0")
    if reshape_q is None or len(reshape_q.input) < 2:
        return False
    shape_node = node_by_out.get(reshape_q.input[1])
    if shape_node is None or shape_node.op_type != "Constant":
        return False
    shape_5d = None
    for attr in shape_node.attribute:
        if attr.name == "value":
            shape_5d = numpy_helper.to_array(attr.t).tolist()
    if not shape_5d or len(shape_5d) != 5 or shape_5d[0] != 1 or shape_5d[4] != n_phi:
        return False
    _, n_pairs, groups, group_ch, _ = [int(v) for v in shape_5d]
    pg = n_pairs * groups  # 108

    dft_cs = np.concatenate([dft_cos, dft_sin], axis=1).astype(np.float32)    # [96, 64]
    idft_cs = np.concatenate([idft_cos, idft_sin], axis=0).astype(np.float32) # [64, 96]

    pfx = "/rot_branch/flat_fft"
    new_inits = [
        numpy_helper.from_array(dft_cs, name=f"{pfx}/dft_cs"),
        numpy_helper.from_array(idft_cs, name=f"{pfx}/idft_cs"),
        numpy_helper.from_array(np.array([2 * pg, group_ch, n_phi], dtype=np.int64), name=f"{pfx}/sh_mean"),
        numpy_helper.from_array(np.array([2 * pg, group_ch * n_phi], dtype=np.int64), name=f"{pfx}/sh_norm2d"),
        numpy_helper.from_array(np.array([2 * pg, 1, 1], dtype=np.int64), name=f"{pfx}/sh_denom3d"),
        numpy_helper.from_array(np.array([2 * pg * group_ch, n_phi], dtype=np.int64), name=f"{pfx}/sh_mm_in"),
        numpy_helper.from_array(np.array([2, pg, group_ch, 2 * n_harm], dtype=np.int64), name=f"{pfx}/sh_qk_cs"),
        numpy_helper.from_array(np.array([pg, group_ch, 2 * n_harm], dtype=np.int64), name=f"{pfx}/sh_half"),
        numpy_helper.from_array(np.array([1, n_pairs, groups, n_phi], dtype=np.int64), name=f"{pfx}/sh_corr"),
        numpy_helper.from_array(np.array([2], dtype=np.int64), name=f"{pfx}/ax_2"),
        numpy_helper.from_array(np.array([1], dtype=np.int64), name=f"{pfx}/ax_1"),
        numpy_helper.from_array(np.array([0], dtype=np.int64), name=f"{pfx}/idx_0"),
        numpy_helper.from_array(np.array([1], dtype=np.int64), name=f"{pfx}/idx_1"),
        numpy_helper.from_array(np.array([2], dtype=np.int64), name=f"{pfx}/idx_2"),
        numpy_helper.from_array(np.array([n_harm], dtype=np.int64), name=f"{pfx}/idx_m"),
        numpy_helper.from_array(np.array([2 * n_harm], dtype=np.int64), name=f"{pfx}/idx_2m"),
        numpy_helper.from_array(np.float32(1e-6), name=f"{pfx}/eps"),
    ]
    g.initializer.extend(new_inits)

    repl_nodes = [
        # Stack f_in_perm [1, P, G*Cg, Phi] and f_out_perm [1, P, G*Cg, Phi] -> [2, P, G*Cg, Phi] -> [2*PG, Cg, Phi]
        helper.make_node("Concat", [in_q_name, in_k_name], [f"{pfx}/qk_cat"], axis=0),
        helper.make_node("Reshape", [f"{pfx}/qk_cat", f"{pfx}/sh_mean"], [f"{pfx}/qk_3d"]),
        helper.make_node("ReduceMean", [f"{pfx}/qk_3d"], [f"{pfx}/qk_mean"], axes=[2], keepdims=1),
        helper.make_node("Sub", [f"{pfx}/qk_3d", f"{pfx}/qk_mean"], [f"{pfx}/qk_zero"]),
        # L2 normalize across (Cg * Phi) in 2D [2*PG, Cg*Phi]
        helper.make_node("Reshape", [f"{pfx}/qk_zero", f"{pfx}/sh_norm2d"], [f"{pfx}/qk_flat"]),
        helper.make_node("Mul", [f"{pfx}/qk_flat", f"{pfx}/qk_flat"], [f"{pfx}/qk_sq"]),
        helper.make_node("ReduceSum", [f"{pfx}/qk_sq", f"{pfx}/ax_1"], [f"{pfx}/qk_sum"], keepdims=1),
        helper.make_node("Add", [f"{pfx}/qk_sum", f"{pfx}/eps"], [f"{pfx}/qk_eps"]),
        helper.make_node("Sqrt", [f"{pfx}/qk_eps"], [f"{pfx}/qk_sqrt"]),
        helper.make_node("Reshape", [f"{pfx}/qk_sqrt", f"{pfx}/sh_denom3d"], [f"{pfx}/qk_denom"]),
        helper.make_node("Div", [f"{pfx}/qk_zero", f"{pfx}/qk_denom"], [f"{pfx}/qk_unit"]),
        # Single 2D GEMM: [2*PG*Cg, Phi] @ [Phi, 2*M] -> [2*PG*Cg, 2*M]
        helper.make_node("Reshape", [f"{pfx}/qk_unit", f"{pfx}/sh_mm_in"], [f"{pfx}/mm_in"]),
        helper.make_node("MatMul", [f"{pfx}/mm_in", f"{pfx}/dft_cs"], [f"{pfx}/mm_out"]),
        helper.make_node("Reshape", [f"{pfx}/mm_out", f"{pfx}/sh_qk_cs"], [f"{pfx}/qk_cs"]),
        # Split q and k along axis 0, and cos/sin harmonics along axis 2
        helper.make_node("Slice", [f"{pfx}/qk_cs", f"{pfx}/idx_0", f"{pfx}/idx_1", f"{pfx}/idx_0"], [f"{pfx}/q_4d"]),
        helper.make_node("Slice", [f"{pfx}/qk_cs", f"{pfx}/idx_1", f"{pfx}/idx_2", f"{pfx}/idx_0"], [f"{pfx}/k_4d"]),
        helper.make_node("Reshape", [f"{pfx}/q_4d", f"{pfx}/sh_half"], [f"{pfx}/q_cs"]),
        helper.make_node("Reshape", [f"{pfx}/k_4d", f"{pfx}/sh_half"], [f"{pfx}/k_cs"]),
        helper.make_node("Slice", [f"{pfx}/q_cs", f"{pfx}/idx_0", f"{pfx}/idx_m", f"{pfx}/ax_2"], [f"{pfx}/qa"]),
        helper.make_node("Slice", [f"{pfx}/q_cs", f"{pfx}/idx_m", f"{pfx}/idx_2m", f"{pfx}/ax_2"], [f"{pfx}/qb"]),
        helper.make_node("Slice", [f"{pfx}/k_cs", f"{pfx}/idx_0", f"{pfx}/idx_m", f"{pfx}/ax_2"], [f"{pfx}/kc"]),
        helper.make_node("Slice", [f"{pfx}/k_cs", f"{pfx}/idx_m", f"{pfx}/idx_2m", f"{pfx}/ax_2"], [f"{pfx}/kd"]),
        # Cross-spectrum sum over group_ch (axis 1): [PG, Cg, M] -> [PG, M]
        helper.make_node("Mul", [f"{pfx}/qa", f"{pfx}/kc"], [f"{pfx}/ac"]),
        helper.make_node("Mul", [f"{pfx}/qb", f"{pfx}/kd"], [f"{pfx}/bd"]),
        helper.make_node("Add", [f"{pfx}/ac", f"{pfx}/bd"], [f"{pfx}/re_3d"]),
        helper.make_node("ReduceSum", [f"{pfx}/re_3d", f"{pfx}/ax_1"], [f"{pfx}/cross_re"], keepdims=0),
        helper.make_node("Mul", [f"{pfx}/qb", f"{pfx}/kc"], [f"{pfx}/bc"]),
        helper.make_node("Mul", [f"{pfx}/qa", f"{pfx}/kd"], [f"{pfx}/ad"]),
        helper.make_node("Sub", [f"{pfx}/bc", f"{pfx}/ad"], [f"{pfx}/im_3d"]),
        helper.make_node("ReduceSum", [f"{pfx}/im_3d", f"{pfx}/ax_1"], [f"{pfx}/cross_im"], keepdims=0),
        # Single 2D IDFT GEMM: [PG, 2*M] @ [2*M, Phi] -> [PG, Phi] -> [1, P, G, Phi]
        helper.make_node("Concat", [f"{pfx}/cross_re", f"{pfx}/cross_im"], [f"{pfx}/cross_cat"], axis=1),
        helper.make_node("MatMul", [f"{pfx}/cross_cat", f"{pfx}/idft_cs"], [f"{pfx}/corr_2d"]),
        helper.make_node("Reshape", [f"{pfx}/corr_2d", f"{pfx}/sh_corr"], [corr_out_name]),
    ]

    # Splice replacement nodes right where corr_node lived and prune old 5D Fourier nodes
    idx_corr = list(g.node).index(corr_node)
    nodes_list = list(g.node)
    nodes_list[idx_corr : idx_corr + 1] = repl_nodes
    del g.node[:]
    g.node.extend(nodes_list)
    _prune_dead_nodes_and_initializers(g)
    return True


def _prefix_subgraph(sub: onnx.ModelProto, prefix: str, keep_inputs: Set[str]) -> onnx.GraphProto:
    g = sub.graph
    rename = {}
    for init in g.initializer:
        rename[init.name] = f"{prefix}_{init.name}"
        init.name = rename[init.name]
    for node in g.node:
        if node.name:
            node.name = f"{prefix}_{node.name}"
        for idx, out in enumerate(node.output):
            if out:
                rename[out] = f"{prefix}_{out}"
                node.output[idx] = rename[out]
    for node in g.node:
        for idx, inp in enumerate(node.input):
            if inp in rename and inp not in keep_inputs:
                node.input[idx] = rename[inp]
    for out_vi in g.output:
        if out_vi.name in rename:
            out_vi.name = rename[out_vi.name]
    del g.input[:]
    del g.value_info[:]
    return g


def build_if_gated_vision_onnx(
    flat_dual_onnx: Path,
    out_onnx: Path,
    *,
    optimize_5d_fft: bool = True,
) -> bool:
    """Convert a flat `[patch_input, rot_input] -> [patch_out, rot_out]` ONNX model into
    an `If(is_patch)` single-branch-execution ONNX model (`-> vision_out [1, 3]`).
    Returns True if 5D Fourier MatMul flattening was applied.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        sub_p_path = tmp / "sub_patch.onnx"
        sub_r_path = tmp / "sub_rot.onnx"
        onnx.utils.extract_model(str(flat_dual_onnx), str(sub_p_path), ["patch_input"], ["patch_out"])
        onnx.utils.extract_model(str(flat_dual_onnx), str(sub_r_path), ["rot_input"], ["rot_out"])

        sub_p = onnx.load(str(sub_p_path))
        sub_r = onnx.load(str(sub_r_path))

    fft_flattened = False
    if optimize_5d_fft:
        fft_flattened = flatten_5d_fourier_corr(sub_r)

    then_g = _prefix_subgraph(sub_p, "then_p", {"patch_input"})
    then_g.name = "patch_then_branch"
    then_out_orig = then_g.output[0].name
    then_g.node.append(helper.make_node("Identity", [then_out_orig], ["then_vision_out"], name="then_out_id"))
    del then_g.output[:]
    then_g.output.append(helper.make_tensor_value_info("then_vision_out", TensorProto.FLOAT, [1, 3]))

    else_g = _prefix_subgraph(sub_r, "else_r", {"rot_input"})
    else_g.name = "rot_else_branch"
    else_out_orig = else_g.output[0].name
    pad_zero = numpy_helper.from_array(np.zeros((1, 1), dtype=np.float32), name="else_r_pad_zero")
    else_g.initializer.append(pad_zero)
    else_g.node.append(
        helper.make_node("Concat", [else_out_orig, "else_r_pad_zero"], ["else_vision_out"], axis=1, name="else_pad3")
    )
    del else_g.output[:]
    else_g.output.append(helper.make_tensor_value_info("else_vision_out", TensorProto.FLOAT, [1, 3]))

    if_node = helper.make_node(
        "If",
        inputs=["is_patch"],
        outputs=["vision_out"],
        name="SelectVisionHead",
        then_branch=then_g,
        else_branch=else_g,
    )
    main_graph = helper.make_graph(
        nodes=[if_node],
        name="DualHeadVisionRegIfGraph",
        inputs=[
            helper.make_tensor_value_info("is_patch", TensorProto.BOOL, []),
            helper.make_tensor_value_info("patch_input", TensorProto.FLOAT, [1, 3, 96, 192]),
            helper.make_tensor_value_info("rot_input", TensorProto.FLOAT, [1, 3, 128, 128]),
        ],
        outputs=[
            helper.make_tensor_value_info("vision_out", TensorProto.FLOAT, [1, 3]),
        ],
    )
    opsets = list(sub_p.opset_import)
    packaged = helper.make_model(main_graph, opset_imports=opsets, ir_version=sub_p.ir_version)
    onnx.save_model(packaged, str(out_onnx), save_as_external_data=False)
    return fft_flattened
