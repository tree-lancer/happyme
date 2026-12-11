"""Pure-Python Unit Tests for ISA Parser, CFG Validator, AXTree Normalizer, and DOM_DIFF Engine."""

from __future__ import annotations

import unittest

from browser_vm.ax_extractor import normalize_ax_snapshot
from browser_vm.dom_diff import compute_dom_diff
from browser_vm.isa import (
    build_ebnf_grammar_for_snapshot,
    format_instruction,
    parse_program,
    validate_program_syntax,
)
from browser_vm.types import TrapType


class TestBrowserMicroVMCore(unittest.TestCase):
    def test_isa_parser_and_formatter(self) -> None:
        program = """
        // Step 1: check and type
        OP_ASSERT_EXISTS #2 "订单关键词"
        OP_CLEAR_AND_TYPE #2 "MacBook Pro"
        OP_SELECT #3 "待发货"
        OP_SCROLL "down" 400
        OP_READ_REGISTER #5 "total_count"
        OP_HALT_DONE "完成搜索"
        """
        insts, trap = parse_program(program)
        self.assertIsNone(trap)
        self.assertEqual(len(insts), 6)
        self.assertEqual(insts[0].opcode, "OP_ASSERT_EXISTS")
        self.assertEqual(insts[0].slot_id, 2)
        self.assertEqual(insts[0].arg_str, "订单关键词")
        self.assertEqual(
            format_instruction(insts[1]), 'OP_CLEAR_AND_TYPE #2 "MacBook Pro"'
        )
        self.assertEqual(format_instruction(insts[3]), 'OP_SCROLL "down" 400')

    def test_isa_trap_on_illegal_instruction_or_slot(self) -> None:
        _, trap = parse_program("OP_UNKNOWN_ACTION #1")
        self.assertIsNotNone(trap)
        assert trap is not None
        self.assertEqual(trap.trap_type, TrapType.ILLEGAL_INSTRUCTION)

        ok, err = validate_program_syntax("OP_CLICK #12", valid_slot_ids={0, 1, 2, 3})
        self.assertFalse(ok)
        self.assertIn("TRAP_INVALID_SLOT_REF", err or "")

    def test_dom_diff_modal_and_slot_mutations(self) -> None:
        raw_f1 = {
            "url": "https://shop.example.com/orders",
            "title": "Orders",
            "viewport": [1280, 800],
            "scroll_y": 0,
            "max_scroll_y": 400,
            "active_modal": None,
            "alerts": [],
            "slots": [
                {
                    "slot_id": 0,
                    "role": "searchbox",
                    "name": "搜索",
                    "value": "",
                    "states": [],
                    "bbox": {"x": 10, "y": 10, "w": 200, "h": 32},
                    "backend_key": "searchbox|搜索|header|#kw",
                },
                {
                    "slot_id": 1,
                    "role": "button",
                    "name": "取消订单",
                    "value": "",
                    "states": [],
                    "bbox": {"x": 10, "y": 80, "w": 80, "h": 32},
                    "backend_key": "button|取消订单|item[ORD-102]|",
                },
            ],
        }
        raw_f2 = {
            "url": "https://shop.example.com/orders",
            "title": "Orders",
            "viewport": [1280, 800],
            "scroll_y": 0,
            "max_scroll_y": 400,
            "active_modal": "确认取消 ORD-102",
            "alerts": ["请确认取消原因"],
            "slots": [
                {
                    "slot_id": 0,
                    "role": "searchbox",
                    "name": "搜索",
                    "value": "AirPods",
                    "states": [],
                    "bbox": {"x": 10, "y": 10, "w": 200, "h": 32},
                    "backend_key": "searchbox|搜索|header|#kw",
                },
                {
                    "slot_id": 1,
                    "role": "button",
                    "name": "取消订单",
                    "value": "",
                    "states": [],
                    "bbox": {"x": 10, "y": 80, "w": 80, "h": 32},
                    "backend_key": "button|取消订单|item[ORD-102]|",
                },
                {
                    "slot_id": 2,
                    "role": "button",
                    "name": "确认取消",
                    "value": "",
                    "states": [],
                    "context_path": "dialog[确认取消 ORD-102]",
                    "bbox": {"x": 400, "y": 300, "w": 90, "h": 36},
                    "backend_key": "button|确认取消|dialog[确认取消 ORD-102]|#confirm",
                },
            ],
        }
        snap1 = normalize_ax_snapshot(raw_f1, frame_id=1)
        snap2 = normalize_ax_snapshot(raw_f2, frame_id=2)
        diff = compute_dom_diff(snap1, snap2)

        self.assertEqual(diff.modal_opened, "确认取消 ORD-102")
        self.assertEqual(diff.added_slot_ids, {2})
        self.assertEqual(diff.modified_slot_ids, {0})
        hint = diff.to_hint_block()
        self.assertIn("MODAL_OPENED", hint)
        self.assertIn("ADDED_SLOTS (1): #2 [button] \"确认取消\"", hint)
        self.assertIn("CHANGED_SLOTS (1): #0 \"搜索\"", hint)

    def test_ebnf_grammar_generation(self) -> None:
        grammar = build_ebnf_grammar_for_snapshot(4)
        self.assertIn('"#0" | "#1" | "#2" | "#3" | "#4"', grammar)
        self.assertIn("OP_TRAP_ESCALATE", grammar)


if __name__ == "__main__":
    unittest.main()
