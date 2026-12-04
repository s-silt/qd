// Button selection shared with the in-process Python browser workbench.
package main

import (
	_ "embed"
	"encoding/json"
	"regexp"
	"strings"
)

//go:embed buttons/keywords.json
var keywordData []byte

var keywords struct{ High, Medium, Negative []string }

func init() {
	if err := json.Unmarshal(keywordData, &keywords); err != nil {
		panic(err)
	}
}

// hintSplitRe splits hint on whitespace/CJK punctuation, matching Python re.split.
var hintSplitRe = regexp.MustCompile(`[\s,，、]+`)

// ScoreCandidate scores a button text. Replicates button_finder.py:score_candidate.
func ScoreCandidate(text, hint string) int {
	if strings.TrimSpace(text) == "" {
		return 0
	}
	t := strings.ToLower(text)
	score := 0

	// hint words: +50 each
	if hint != "" {
		for _, word := range hintSplitRe.Split(strings.ToLower(hint), -1) {
			if word != "" && strings.Contains(t, word) {
				score += 50
			}
		}
	}

	// high keywords: +20 each
	for _, kw := range keywords.High {
		if strings.Contains(text, kw) || strings.Contains(t, strings.ToLower(kw)) {
			score += 20
		}
	}

	// medium keywords: +5 each
	for _, kw := range keywords.Medium {
		if strings.Contains(text, kw) || strings.Contains(t, strings.ToLower(kw)) {
			score += 5
		}
	}

	// negative keywords: -30 each
	for _, kw := range keywords.Negative {
		if strings.Contains(text, kw) || strings.Contains(t, strings.ToLower(kw)) {
			score -= 30
		}
	}

	return score
}

// ButtonCandidate represents one clickable element found by JSFindCandidates.
type ButtonCandidate struct {
	Text     string `json:"text"`
	Tag      string `json:"tag"`
	Selector string `json:"selector"`
	Quality  string `json:"quality"`
	Href     string `json:"href"`
	Score    int    `json:"_score,omitempty"`
}

// PickButton picks the candidate with the highest score > 0.
// Returns (chosen, top10_sorted). Replicates button_finder.py:pick_button.
func PickButton(candidates []ButtonCandidate, hint string) (*ButtonCandidate, []ButtonCandidate) {
	type scored struct {
		score int
		c     ButtonCandidate
	}
	var list []scored
	for _, c := range candidates {
		list = append(list, scored{ScoreCandidate(c.Text, hint), c})
	}
	// sort descending
	for i := 0; i < len(list); i++ {
		for j := i + 1; j < len(list); j++ {
			if list[j].score > list[i].score {
				list[i], list[j] = list[j], list[i]
			}
		}
	}
	// top 10
	end := len(list)
	if end > 10 {
		end = 10
	}
	top := make([]ButtonCandidate, end)
	for i, s := range list[:end] {
		top[i] = s.c
		top[i].Score = s.score
	}
	if len(list) > 0 && list[0].score > 0 {
		chosen := list[0].c
		return &chosen, top
	}
	return nil, top
}

// JSFindCandidates is the DOM selector used by both browser engines.
//
//go:embed buttons/candidates.js
var JSFindCandidates string
